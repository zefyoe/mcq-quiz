"""Private draft -> immutable fee invoice -> PDF/Gmail workflow.

This module never submits claims to health insurers. All money uses integer cents.
"""
import json
import re
import secrets
import uuid
from base64 import b64encode
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from flask import abort, jsonify, make_response, render_template, request, url_for
from sqlalchemy import text
from reception import secretary, event
from models import BillingEvent, AppointmentTrash, InvoiceDocumentArchive
from gmail_reporting import send_gmail_message
from zoneinfo import ZoneInfo

METHODS={'bank':'Extrait bancaire','cash':'Espèces reçues','terminal':'Terminal confirmé'}
INSURER={'pending':'À suivre','submitted':'Transmise','received':'Reçue','disputed':'À vérifier'}
COLLECTION={'desk':'À l’accueil','later':'Plus tard','check':'À vérifier'}
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm.exc import StaleDataError
from models import (db, Appointment, AppointmentHold, AppointmentPatientDetails, HistoricalDossier,
                    InvoiceSettings, PatientInvoice, InvoiceSequence, InvoiceDelivery)
from practice_settings import AGENDA_ONLY, PRACTICE_NAME, PRACTICE_SHORT_NAME, practice_address
from payment_qr import payment_account_error, transfer_png
from inami_ultrasound_catalog import INAMI_ULTRASOUND_BY_CODE, INTERNAL_INAMI_CODES, INTERNAL_INAMI_CHOICES
from invoice_pdf import create_invoice_pdf, euro
from report_mail import ReportMailError, valid_email

SETTINGS_FIELDS = {'legal_name':255,'display_name':120,'address':700,'enterprise_number':30,
    'doctor_name':255,'doctor_inami':40,'account_holder':255,'iban':50,'bic':20,'email':254,'phone':80,'vat_note':500}
DATA_FIELDS = {'patient_name':255,'patient_email':254,'patient_street':255,'patient_postcode':20,
    'patient_city':120,'patient_country':80,'national_number':15,'examination':1000,'examination_date':10,
    'billing_code':6,'doctor_name':255,'doctor_inami':40,'prescriber_name':255,'mutuality':150,'insurance_status':16}


def unpack(value):
    return json.loads(value or '{}')


def report_billing(context_key):
    """Read only the handoff fields. Viewing a report must not create an invoice."""
    item = PatientInvoice.query.filter_by(context_key=context_key).first()
    if not item:
        return dict(source_key=context_key, revision=0, patient_cents=None)
    return dict(source_key=context_key, revision=item.revision, id=item.id,
                state=item.state, patient_cents=unpack(item.data_json)['patient_cents'])


def money(value):
    try:
        amount=Decimal(str(value).strip().replace(',','.'))
        if not amount.is_finite() or amount<0 or amount>10000 or amount*100 != (amount*100).to_integral():
            raise ValueError()
        return int(amount*100)
    except (ValueError, InvalidOperation):
        raise ValueError('Indiquez un montant de 0 à 10 000 EUR avec deux décimales maximum.') from None


def valid_iban(value):
    if not re.fullmatch(r'[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}',value):
        return False
    return int(''.join(str(ord(c)-55) if c.isalpha() else c for c in value[4:]+value[:4]))%97==1


def settings_data():
    row=db.session.get(InvoiceSettings,1)
    result=dict(display_name=PRACTICE_NAME,legal_name='',address=practice_address(),enterprise_number='',
        doctor_name='',doctor_inami='',account_holder='',iban='',bic='',email='',phone='',vat_note='',
        default_patient_cents=2000,convention_status='unconfirmed')
    if row: result.update(unpack(row.data_json))
    return result,row.revision if row else 0


def settings_missing(data):
    return [name for name in ('legal_name','address','enterprise_number','doctor_name','doctor_inami','account_holder','iban') if not data.get(name)]


def report_radiologists():
    settings, _ = settings_data()
    names = [settings['doctor_name'], *settings.get('report_radiologists', '').splitlines()]
    return list(dict.fromkeys(name.strip() for name in names if name.strip()))


def invoice_payload(item):
    issuer = unpack(item.issuer_json) if item.state == 'issued' else settings_data()[0]
    issuer.pop('report_radiologists', None)
    data=unpack(item.data_json)
    if secretary():data.pop('national_number',None)
    return dict(id=item.id,state=item.state,revision=item.revision,number=item.number or '',data=data,
        issuer=issuer, qr_error=payment_account_error(issuer) if AGENDA_ONLY else '',
        invoice_date=item.invoice_date.isoformat() if item.invoice_date else '',due_date=item.due_date.isoformat() if item.due_date else '',
        paid_on=item.paid_on.isoformat() if item.paid_on else '',email_state=item.email_state,
        last_recipient=item.last_recipient,last_sent_at=item.last_sent_at.isoformat() if item.last_sent_at else '',
        pdf_url=url_for('admin_invoice_pdf',invoice_id=item.id))


def register_internal_invoices(app, *, exam_labels, slots, admin_required, ensure_schema, csrf_token, now, record_key, gmail_connection, send_invoice):
    def authorize(write=False):
        denied=admin_required()
        if denied: return denied
        if write and not secrets.compare_digest(request.form.get('csrf_token',''),csrf_token()): abort(400)
        ensure_schema()

    def item_or_404(invoice_id,lock=False):
        query=PatientInvoice.query.filter_by(id=invoice_id)
        item=(query.with_for_update() if lock else query).first()
        if item is None or (secretary() and item.context_key.startswith('historical:')): abort(404)
        return item

    def stale(item):
        return request.form.get('revision',type=int)!=item.revision

    def failure(message,status=400):
        db.session.rollback()
        return jsonify(ok=False,error=message),status

    def appointment_sources(words=(), limit=None, day=None):
        matches = []
        appointments=db.session.query(Appointment.id,Appointment.starts_at,Appointment.patient_name,
            Appointment.inami_code,Appointment.appointment_type,Appointment.created_at)
        if day:
            start=datetime.combine(day,datetime.min.time()); end=start+timedelta(days=1)
            appointments=appointments.filter(Appointment.starts_at>=start,Appointment.starts_at<end)
        for word in words:
            appointments=appointments.filter(Appointment.patient_name.icontains(word,autoescape=True))
        for record in appointments.order_by(Appointment.starts_at,Appointment.id).limit(limit):
            code=record.inami_code or record.appointment_type
            key=record_key(Appointment(id=record.id,starts_at=record.starts_at,patient_name=record.patient_name,created_at=record.created_at))
            matches.append(dict(appointment_id=record.id,context_key=key,
                patient_name=record.patient_name,starts_at=record.starts_at.isoformat(timespec='minutes'),
                examination=(exam_labels.get(code) if day else None) or INAMI_ULTRASOUND_BY_CODE.get(code,{}).get('label_fr') or record.appointment_type or 'Examen échographique',
                kind='Rendez-vous'))
        # Older reservations store names in JSON text. Read that small field
        # safely, including legacy malformed entries, and ignore booking claims.
        booked=db.session.query(Appointment.id).filter(Appointment.starts_at==AppointmentHold.starts_at).exists()
        holds=db.session.query(AppointmentHold.starts_at,AppointmentHold.token,AppointmentHold.draft_data).filter(~booked).order_by(AppointmentHold.starts_at)
        if day:holds=holds.filter(AppointmentHold.starts_at>=start,AppointmentHold.starts_at<end)
        found=0
        for stamp,token,raw in holds.yield_per(200):
            try:draft=unpack(raw)
            except (ValueError,TypeError):continue
            if not isinstance(draft,dict):continue
            name=str(draft.get('patient_name') or '')
            if not name.strip() or not all(word.casefold() in name.casefold() for word in words):continue
            code=draft.get('inami_code','')
            matches.append(dict(reservation_start=stamp.isoformat(timespec='minutes'),
                context_key=record_key(AppointmentHold(starts_at=stamp,token=token)),patient_name=name,
                starts_at=stamp.isoformat(timespec='minutes'),
                examination=(exam_labels.get(code) if day else None) or INAMI_ULTRASOUND_BY_CODE.get(code,{}).get('label_fr') or 'Examen échographique',kind='Rendez-vous'))
            found+=1
            if limit is not None and found >= limit:break
        return matches

    @app.get('/admin/appointments/invoices')
    def admin_invoice_list():
        denied=authorize()
        if denied: return denied
        page=max(1,request.args.get('page',1,type=int));size=40
        status=request.args.get('status','all')
        if status not in {'all','draft','outstanding','paid'}:status='all'
        query=visible_invoices()
        payable=db.cast(PatientInvoice.data_json,db.JSON)['patient_cents'].as_integer()>0 if db.engine.dialect.name=='postgresql' else db.func.json_extract(PatientInvoice.data_json,'$.patient_cents')>0
        counts=dict(all=query.count(),draft=query.filter_by(state='draft').count(),
            outstanding=query.filter(PatientInvoice.state=='issued',payable,PatientInvoice.paid_on.is_(None)).count(),
            paid=query.filter(PatientInvoice.paid_on.is_not(None)).count())
        if status=='draft':query=query.filter_by(state='draft')
        elif status=='outstanding':query=query.filter(PatientInvoice.state=='issued',payable,PatientInvoice.paid_on.is_(None))
        elif status=='paid':query=query.filter(PatientInvoice.paid_on.is_not(None))
        # Unbilled appointments stay linked to the live calendar until the first edit.
        billed = {key for key, in db.session.query(PatientInvoice.context_key)}
        pending = sorted((row for row in appointment_sources() if row['context_key'] not in billed),
                         key=lambda row: row['starts_at'])
        counts['all'] += len(pending)
        counts['draft'] += len(pending)
        if status not in {'all', 'draft'}:
            pending = []
        total=counts[status]
        page=min(page,max(1,(total+size-1)//size))
        offset = (page - 1) * size
        saved_count = total - len(pending)
        items = query.order_by(PatientInvoice.created_at.desc(), PatientInvoice.id).offset(offset).limit(size).all()
        pending_start = max(0, offset - saved_count)
        pending_page = pending[pending_start:pending_start + size - len(items)]
        listing=dict(pending=pending_page, invoices=[invoice_payload(item) for item in items],page=page,total=total,page_size=size,
            invoice_status=status,invoice_counts=counts,today=now().date(),euro=euro)
        if request.args.get('fragment')=='1':
            return jsonify(ok=True,html=render_template('_invoice_list.html',**listing))
        settings,revision=settings_data()
        return render_template('internal_invoices.html',internal_agenda=True,billing_page=True,
            **listing,csrf_token=csrf_token(),invoice_settings=settings,settings_revision=revision,
            invoice_settings_missing=settings_missing(settings),gmail_ready=bool(gmail_connection()),
            billing_choices=INTERNAL_INAMI_CHOICES)

    @app.route('/admin/appointments/invoices/qr', methods=['GET', 'POST'])
    @app.get('/admin/appointments/invoices/<invoice_id>/qr')
    def admin_payment_qr(invoice_id=None):
        editing = request.method == 'POST'
        denied = authorize(editing)
        if denied:
            return denied
        if not AGENDA_ONLY:
            abort(404)
        if invoice_id:
            item = item_or_404(invoice_id)
            cents = unpack(item.data_json)['patient_cents']
            if item.state != 'issued' or item.paid_on or cents <= 0:
                return render_template('payment_qr.html', error='Aucun paiement à effectuer.'), 409
            issuer = unpack(item.issuer_json)
            reference = item.number
        else:
            issuer, _ = settings_data()
            cents, reference = 1526, 'USW'
            if editing:
                raw = request.form.get('amount', '').strip()
                if not re.fullmatch(r'[0-9]{1,5}([.,][0-9]{1,2})?', raw):
                    return failure('Indiquez un montant en euros avec deux décimales maximum.')
                try:
                    cents = money(raw)
                except ValueError as exc:
                    return failure(str(exc))
                if cents == 0:
                    return failure('Le montant doit être supérieur à zéro.')
        error = payment_account_error(issuer)
        if error:
            if editing:
                return failure(error, 409)
            return render_template('payment_qr.html', error=error), 409
        image = b64encode(transfer_png(issuer, cents, reference)).decode('ascii')
        payment = dict(image=image, amount=euro(cents).replace('EUR', '€'),
                       holder=issuer['account_holder'], iban=issuer['iban'], reference=reference)
        if editing:
            return jsonify(ok=True, **payment)
        return render_template('payment_qr.html', **payment, editable=not invoice_id, csrf_token=csrf_token())

    @app.route('/admin/appointments/invoices/settings',methods=['GET','POST'])
    def admin_invoice_settings():
        denied=authorize(request.method=='POST')
        if denied:return denied
        settings,revision=settings_data()
        if request.method=='GET':return jsonify(ok=True,settings=settings,revision=revision,missing=settings_missing(settings))
        if request.form.get('revision',type=int)!=revision:return failure('Les coordonnées ont changé. Rechargez-les avant de sauvegarder.',409)
        for name,limit in SETTINGS_FIELDS.items():
            value=request.form.get(name,'').strip()
            if len(value)>limit:return failure('Le champ '+name+' est trop long.')
            settings[name]=value
        if AGENDA_ONLY and 'report_radiologists' in request.form:
            names = request.form['report_radiologists'].strip()
            if len(names) > 2000 or any(len(name.strip()) > 255 for name in names.splitlines()):
                return failure('Limitez chaque nom de radiologue à 255 caractères et la liste à 2 000 caractères.')
            if names and not settings['doctor_name']:
                return failure('Indiquez le nom du radiologue principal.')
            settings['report_radiologists'] = names
        settings['iban']=re.sub(r'\s','',settings['iban']).upper()
        settings['doctor_inami']=re.sub(r'[ .-]','',settings['doctor_inami'])
        settings['enterprise_number']=re.sub(r'[ .-]','',settings['enterprise_number'])
        if settings['iban'] and not valid_iban(settings['iban']):return failure('Le numéro IBAN est invalide.')
        if settings['doctor_inami'] and not re.fullmatch(r'\d{11}',settings['doctor_inami']):return failure('Le numéro INAMI du médecin doit contenir 11 chiffres.')
        enterprise=settings['enterprise_number']
        if enterprise and (not re.fullmatch(r'\d{10}',enterprise) or 97-int(enterprise[:8])%97!=int(enterprise[8:])):
            return failure('Le numéro BCE est invalide. Vérifiez les 10 chiffres et la clé de contrôle.')
        if settings['email'] and not valid_email(settings['email']):return failure('Adresse e-mail du cabinet invalide.')
        status=request.form.get('convention_status','unconfirmed')
        if status not in {'unconfirmed','conventionne','non_conventionne','partiel'}:return failure('Choisissez le statut de conventionnement.')
        settings['convention_status']=status
        try:settings['default_patient_cents']=money(request.form.get('default_patient_amount','20.00'))
        except ValueError as error:return failure(str(error))
        row=db.session.get(InvoiceSettings,1)
        if row is None:row=InvoiceSettings(id=1);db.session.add(row)
        event(None,"Paramètres de facturation mis à jour")
        row.data_json=json.dumps(settings,ensure_ascii=False)
        try:db.session.commit()
        except (IntegrityError,StaleDataError):return failure('Les coordonnées ont changé. Rechargez la page.',409)
        return jsonify(ok=True,settings=settings,revision=row.revision,missing=settings_missing(settings),
                       qr_error=payment_account_error(settings) if AGENDA_ONLY else '')

    @app.get('/admin/appointments/invoices/tariff/<code>')
    def admin_invoice_tariff(code):
        denied=authorize()
        if denied:return denied
        if code not in INTERNAL_INAMI_CODES:abort(404)
        tariff=INAMI_ULTRASOUND_BY_CODE[code]
        return jsonify(ok=True,code=code,label=tariff['label_fr'],ticket_cents=tariff['exam_patient_share_cents'],
            insurance_cents=tariff['exam_reimbursement_cents'],reference='2026-01-01')

    @app.post('/admin/appointments/invoices/patients/search')
    def admin_invoice_patient_search():
        denied=authorize(True)
        if denied:return denied
        # Keep patient search terms out of URLs and access logs. Fetch only
        # identity/exam columns; scans and report contents are never loaded.
        term=' '.join(request.form.get('q','').split())
        if len(term)>120:return failure('La recherche est trop longue.')
        if len(term)<2:return jsonify(ok=True,patients=[],limited=False)
        words=term.split();limit=40;matches=[]
        matches.extend(appointment_sources(words, limit + 1))
        history=db.session.query(HistoricalDossier.id,HistoricalDossier.examined_on,
            HistoricalDossier.patient_name,HistoricalDossier.examination)
        for word in words:
            history=history.filter(HistoricalDossier.patient_name.icontains(word,autoescape=True))
        for record in [] if secretary() else history.order_by(HistoricalDossier.examined_on,HistoricalDossier.id).limit(limit+1):
            matches.append(dict(historical_id=record.id,context_key='historical:'+str(record.id),
                patient_name=record.patient_name,starts_at=record.examined_on.isoformat(),
                examination=record.examination,kind='Ancien dossier'))
        matches.sort(key=lambda item:(item['starts_at'],item['patient_name'],item['context_key']))
        limited=len(matches)>limit;matches=matches[:limit]
        keys=[item['context_key'] for item in matches]
        invoices={item.context_key:item for item in PatientInvoice.query.filter(PatientInvoice.context_key.in_(keys)).all()} if keys else {}
        for item in matches:
            existing=invoices.get(item.pop('context_key'))
            if existing:item.update(invoice_id=existing.id,invoice_number=existing.number or '',invoice_state=existing.state)
        return jsonify(ok=True,patients=matches,limited=limited)

    @app.post('/admin/appointments/invoices')
    def admin_invoice_create():
        denied=authorize(True)
        if denied:return denied
        values=request.form;source={};settings,_=settings_data()
        requested_cents = None
        if 'patient_amount' in values:
            if not AGENDA_ONLY or secretary() or values.get('historical_id'):
                abort(403)
            if not values.get('source_key') or values.get('revision', type=int) is None:
                return failure('Rouvrez le dossier pour vérifier la facture.', 409)
            amount = values['patient_amount'].strip()
            if not re.fullmatch(r'[0-9]{1,5}([.,][0-9]{1,2})?', amount):
                return failure('Indiquez un montant en euros avec deux décimales maximum.')
            try:
                requested_cents = money(amount)
            except ValueError as error:
                return failure(str(error))
        if values.get('historical_id'):
            if secretary():abort(403)
            record=HistoricalDossier.query.filter_by(id=values.get('historical_id',type=int)).with_for_update().first()
            if record is None:abort(404)
            key='historical:'+str(record.id)
            source=dict(patient_name=record.patient_name,examination=record.examination,
                examination_date=record.examined_on.isoformat(),billing_code=record.billing_code,national_number=record.national_number)
        else:
            aid=values.get('appointment_id',type=int)
            if aid:
                record=Appointment.query.filter_by(id=aid).with_for_update().first()
                if record is None:abort(404)
                source=dict(patient_name=record.patient_name,patient_email=record.patient_email,
                    examination_date=record.starts_at.date().isoformat(),billing_code=record.inami_code or record.appointment_type,
                    prescriber_name=record.referring_doctor or '',insurance_status=record.insurance_status or '')
            else:
                try:stamp=datetime.fromisoformat(values.get('reservation_start',''))
                except ValueError:abort(400)
                record=AppointmentHold.query.filter_by(starts_at=stamp).with_for_update().first()
                if record is None:abort(404)
                source=dict(record.draft,examination_date=record.starts_at.date().isoformat(),billing_code=record.draft.get('inami_code',''))
            key=record_key(record)
            details=db.session.get(AppointmentPatientDetails,key)
            if details:
                source.update(national_number=details.national_number,billing_code=details.billing_code or source.get('billing_code',''))
        if values.get('source_key') and values['source_key'] != key:
            return failure('Ce rendez-vous a changé. Actualisez la liste.', 409)
        existing=PatientInvoice.query.filter_by(context_key=key).with_for_update().first()
        if requested_cents is not None:
            if existing and existing.state != 'draft':
                return failure('Facture déjà émise. Ouvrez-la dans Factures pour la consulter.', 409)
            if (existing and (existing.id != values.get('invoice_id') or stale(existing))) or (
                    not existing and (values.get('revision', type=int) != 0 or values.get('invoice_id'))):
                return failure('Ce brouillon a changé. Rouvrez le dossier avant de modifier le montant.', 409)
            if existing:
                data = unpack(existing.data_json)
                previous = data['patient_cents']
                if previous != requested_cents:
                    data['patient_cents'] = requested_cents
                    existing.updated_at = datetime.utcnow()
                    return update(existing, data, f'Brouillon modifié depuis le dossier · Patient {euro(previous)} → {euro(requested_cents)}')
        if existing:return jsonify(ok=True,invoice=invoice_payload(existing),existing=True)
        code=source.get('billing_code','');tariff=INAMI_ULTRASOUND_BY_CODE.get(code,{}) if code in INTERNAL_INAMI_CODES else {}
        data={name:str(source.get(name,'') or '') for name in DATA_FIELDS}
        data.update(examination=source.get('examination') or tariff.get('label_fr','Examen échographique'),
            patient_country='' if AGENDA_ONLY else 'Belgique',doctor_name=settings['doctor_name'],doctor_inami=settings['doctor_inami'],
            patient_cents=settings['default_patient_cents'] if requested_cents is None else requested_cents,
            insurance_cents=tariff.get('exam_reimbursement_cents',0),tariff_reference='2026-01-01' if tariff else '')
        item=PatientInvoice(id=str(uuid.uuid4()),context_key=key,data_json=json.dumps(data,ensure_ascii=False))
        db.session.add(item)
        event(item,'Brouillon créé · Patient '+euro(data['patient_cents'])+' · Mutualité '+euro(data['insurance_cents']))
        try:db.session.commit()
        except IntegrityError:
            db.session.rollback();item=PatientInvoice.query.filter_by(context_key=key).first()
            if item is None or requested_cents is not None:return failure('Rouvrez le dossier pour vérifier la facture.',409)
        return jsonify(ok=True,invoice=invoice_payload(item))

    @app.route('/admin/appointments/invoices/<invoice_id>',methods=['GET','POST'])
    def admin_invoice_detail(invoice_id):
        denied=authorize(request.method=='POST')
        if denied:return denied
        item=item_or_404(invoice_id)
        if request.method=='GET':return jsonify(ok=True,invoice=invoice_payload(item),gmail_ready=bool(gmail_connection()),missing=settings_missing(settings_data()[0]))
        if item.state!='draft':return failure('Une facture émise est figée. Les coordonnées et montants ne peuvent plus être modifiés.',409)
        if stale(item):return failure('Ce brouillon a changé dans une autre fenêtre. Rechargez-le avant de modifier.',409)
        data=unpack(item.data_json)
        before=data.copy()
        if AGENDA_ONLY and not secretary() and 'patient_first_name' in request.form:
            first = request.form['patient_first_name'].strip()
            last = request.form.get('patient_last_name', '').strip()
            if not first or not last or len(first) + len(last) + 1 > 255:
                return failure('Indiquez un prénom et un nom (255 caractères maximum au total).')
            # Keep the split for compound given names. Older consumers use the full name.
            data.update(patient_name=f'{first} {last}', patient_first_name=first, patient_last_name=last)
        for name,limit in DATA_FIELDS.items():
            if secretary() and name in ('national_number','examination_date','doctor_name','doctor_inami','patient_name'):
                if name.startswith('doctor_') and not data.get(name):data[name]=settings_data()[0][name]
                continue
            if name not in request.form:
                continue  # Contact fields omitted by the compact editor stay intact.
            if name == 'patient_name':
                if 'patient_first_name' in request.form:
                    continue
                data.pop('patient_first_name', None)
                data.pop('patient_last_name', None)
            value=request.form[name].strip()
            if len(value)>limit:return failure('Le champ '+name+' est trop long.')
            data[name]=value
        if 'patient_email' in request.form and data['patient_email'] and not valid_email(data['patient_email']):return failure('Adresse e-mail du patient invalide.')
        data['national_number']=re.sub(r'[ .-]','',data['national_number'])
        if data['national_number'] and not re.fullmatch(r'\d{11}',data['national_number']):return failure('Le numéro de dossier doit contenir 11 chiffres.')
        data['doctor_inami']=re.sub(r'[ .-]','',data['doctor_inami'])
        if data['billing_code'] and data['billing_code'] not in INTERNAL_INAMI_CODES:return failure('Choisissez un code INAMI de la liste.')
        try:
            data.update({name+'_cents':money(request.form.get(name+'_amount','')) for name in ('patient','insurance')})
        except ValueError as error:return failure(str(error))
        if 'ticket_amount' in request.form:
            return failure('Rechargez la page pour utiliser le nouveau formulaire.', 409)
        data.pop('ticket_cents', None)
        labels=dict(zip(DATA_FIELDS,('Identité','E-mail','Rue','Code postal','Localité','Pays','N° dossier',
            'Examen','Date','Code INAMI','Médecin','INAMI médecin','Prescripteur','Mutualité','Assurabilité')))
        changes=[labels[k] for k in DATA_FIELDS if before.get(k)!=data.get(k)]
        for k,title in [('patient_cents','Patient'),('insurance_cents','Mutualité')]:
            if before.get(k)!=data[k]:
                changes.append(title+' '+euro(before.get(k,0))+' → '+euro(data[k]))
        if changes:
            event(item,'Brouillon modifié · '+' · '.join(changes)+reason_note())
        item.data_json=json.dumps(data,ensure_ascii=False);item.updated_at=datetime.utcnow()
        try:db.session.commit()
        except StaleDataError:return failure('Le brouillon a changé. Vos saisies restent dans le formulaire.',409)
        return jsonify(ok=True,invoice=invoice_payload(item))

    @app.post('/admin/appointments/invoices/<invoice_id>/issue')
    def admin_invoice_issue(invoice_id):
        denied=authorize(True)
        if denied:return denied
        item=item_or_404(invoice_id,True)
        if item.state=='issued':return jsonify(ok=True,invoice=invoice_payload(item))
        if item.state!='draft' or stale(item):return failure('Rechargez le dernier brouillon avant de l’émettre.',409)
        issuer,_=settings_data();data=unpack(item.data_json)
        if AppointmentTrash.query.filter_by(context_key=item.context_key,restored_at=None).first():
            return failure('Rendez-vous annulé. Rétablissez-le avant émission.',409)
        if secretary() and not data.get('performed'):return failure('Confirmez la réalisation de l’examen avant émission.')
        if settings_missing(issuer):return failure('Complétez les coordonnées de facturation du cabinet dans Paramètres.')
        issuer.pop('report_radiologists', None)
        required=('patient_name','examination','examination_date','billing_code','doctor_name','doctor_inami')
        if any(not data.get(name) for name in required):return failure('Complétez le patient, le médecin et l’examen avant d’émettre.')
        if not AGENDA_ONLY and not all(data.get(k) for k in ('patient_street','patient_postcode','patient_city','mutuality')):
            return failure('Complétez l’adresse et la mutualité du patient.')
        if len([c for c in data['patient_name'] if c.isalpha()])<5 or len(data['patient_name'].split())<2:return failure('Indiquez le prénom et le nom complets du patient.')
        if data['billing_code'] not in INTERNAL_INAMI_CODES or not re.fullmatch(r'\d{11}',data['doctor_inami']):return failure('Vérifiez le code de l’examen et le numéro INAMI du médecin.')
        try:exam_date=date.fromisoformat(data['examination_date'])
        except ValueError:return failure('Date de l’examen invalide.')
        today=now().date()
        if exam_date>today:return failure('Vous pouvez préparer le brouillon maintenant et l’émettre après réalisation de l’examen.')
        if data.get('insurance_status') not in {'normal','bim'}:return failure('Vérifiez l’assurabilité : statut normal ou BIM.')
        if 'ticket_cents' in data:
            return failure('Vérifiez les deux montants et enregistrez le brouillon avant émission.')
        reference = INAMI_ULTRASOUND_BY_CODE[data['billing_code']]['exam_patient_share_cents']
        restricted = data['insurance_status'] == 'bim' or issuer.get('convention_status') == 'conventionne'
        if restricted and data['patient_cents'] > reference:
            return failure('La part patient dépasse la référence pour cet examen. Vérifiez le montant du justificatif.')
        # Allocate a number atomically in the same transaction as the immutable PDF.
        try:
            db.session.execute(text('INSERT INTO invoice_sequence (year,next_value) VALUES (:year,0) ON CONFLICT (year) DO NOTHING'),{'year':today.year})
            sequence=db.session.execute(text('UPDATE invoice_sequence SET next_value=next_value+1 WHERE year=:year RETURNING next_value'),{'year':today.year}).scalar_one()
            item.number=f'{PRACTICE_SHORT_NAME.upper()}-{today.year}-{sequence:05d}'
            item.invoice_date=today;item.due_date=today+timedelta(days=30);item.state='issued'
            item.issuer_json=json.dumps(issuer,ensure_ascii=False)
            item.pdf_data=create_invoice_pdf(data=data,issuer=issuer,number=item.number,invoice_date=today)
            event(item,'Examen réalisé · Facture émise '+item.number+' · Patient '+euro(data['patient_cents'])+' · Mutualité '+euro(data['insurance_cents']))
            item.updated_at=datetime.utcnow();db.session.commit()
        except (IntegrityError,StaleDataError):return failure('La facture vient de changer. Rechargez-la : aucun second numéro n’a été attribué.',409)
        except SQLAlchemyError:return failure('Émission non confirmée. Réessayez sans recréer le brouillon.',503)
        return jsonify(ok=True,invoice=invoice_payload(item))

    @app.post('/admin/appointments/invoices/<invoice_id>/amount')
    def admin_invoice_correct_amount(invoice_id):
        denied = authorize(True)
        if denied:
            return denied
        if not AGENDA_ONLY or secretary():
            abort(403)
        item = item_or_404(invoice_id, lock=True)
        if item.state != 'issued' or stale(item):
            return failure('La facture a changé. Rouvrez-la avant de corriger le montant.', 409)
        if item.paid_on:
            return failure('Un paiement est déjà enregistré pour cette facture.', 409)
        if item.email_state in ('sending', 'uncertain'):
            return failure('Vérifiez d’abord l’envoi de la facture dans Gmail.', 409)

        reason = request.form.get('reason', '').strip()
        if not reason or len(reason) > 300:
            return failure('Indiquez le motif de correction (300 caractères maximum).')
        try:
            cents = money(request.form.get('patient_amount', ''))
        except ValueError as error:
            return failure(str(error))
        data = unpack(item.data_json)
        previous = data['patient_cents']
        if previous == cents:
            return failure('Le nouveau montant est identique au montant actuel.')
        issuer = unpack(item.issuer_json)
        if data.get('insurance_status') == 'bim' or issuer.get('convention_status') == 'conventionne':
            tariff = INAMI_ULTRASOUND_BY_CODE.get(data.get('billing_code'))
            if not tariff or cents > tariff['exam_patient_share_cents']:
                return failure('Vérifiez la part patient autorisée pour cet examen.')

        version = data.get('document_version', 1)
        data.update(patient_cents=cents, document_version=version + 1,
                    corrected_on=now().date().strftime('%d/%m/%Y'))
        pdf = create_invoice_pdf(data=data, issuer=issuer, number=item.number, invoice_date=item.invoice_date)
        db.session.add(InvoiceDocumentArchive(invoice_id=item.id, version=version, pdf_data=item.pdf_data))
        item.pdf_data = pdf
        item.data_json = json.dumps(data, ensure_ascii=False)
        item.email_state = 'idle'
        item.last_sent_at = None
        item.updated_at = datetime.utcnow()
        event(item, f"Facture rectifiée (v{version + 1}) · Part patient {euro(previous)} → {euro(cents)} · Motif : {reason}")
        try:
            db.session.commit()
        except (IntegrityError, StaleDataError):
            return failure('La facture a changé. Rouvrez-la pour vérifier le montant.', 409)
        return jsonify(ok=True, invoice=invoice_payload(item))

    @app.get('/admin/appointments/invoices/<invoice_id>/pdf')
    def admin_invoice_pdf(invoice_id):
        denied=authorize()
        if denied:return denied
        item=item_or_404(invoice_id)
        version = request.args.get('version')
        if version is not None:
            if secretary() or not AGENDA_ONLY:abort(403)
            if not re.fullmatch(r'[1-9][0-9]{0,8}', version):
                abort(404)
            archive = db.session.get(InvoiceDocumentArchive, (item.id, int(version)))
            if archive is None:
                abort(404)
            pdf = archive.pdf_data
        elif item.state=='issued':pdf=item.pdf_data
        else:pdf=create_invoice_pdf(data=unpack(item.data_json),issuer=settings_data()[0],number='BROUILLON-'+item.id[:8],invoice_date=now().date(),draft=True)
        response=make_response(pdf);response.headers['Content-Type']='application/pdf'
        response.headers['Content-Disposition']=('attachment' if request.args.get('download')=='1' else 'inline')+'; filename="facture-'+(item.number or item.id)+(('-v'+version) if version else '')+'.pdf"'
        response.headers['X-Content-Type-Options']='nosniff';response.headers['Cache-Control']='private, no-store'
        return response

    @app.post('/admin/appointments/invoices/<invoice_id>/email')
    def admin_invoice_email(invoice_id):
        denied=authorize(True)
        if denied:return denied
        item=item_or_404(invoice_id,True)
        if item.state!='issued':return failure('Émettez la facture avant son envoi.',409)
        if request.form.get('document_version', 1, type=int) != unpack(item.data_json).get('document_version', 1):
            return failure('Le montant de cette facture a changé. Vérifiez le PDF corrigé avant son envoi.', 409)
        connection=gmail_connection()
        if not connection:return failure('Connectez Gmail depuis l’agenda pour envoyer la facture.',503)
        recipient=request.form.get('recipient','').strip();token=request.form.get('delivery_token','')
        if not valid_email(recipient) or not re.fullmatch(r'[0-9a-f-]{36}',token):return failure('Vérifiez le destinataire et rechargez la facture.')
        if request.form.get('patient_agreement')!='1':return failure('Confirmez l’accord du patient et l’adresse du destinataire.')
        existing=db.session.get(InvoiceDelivery,token)
        if existing:
            if existing.invoice_id!=item.id or existing.recipient!=recipient:return failure('Cet envoi correspond à une autre opération.',409)
            if existing.status=='sent':return jsonify(ok=True,invoice=invoice_payload(item),message='Envoi déjà confirmé. Aucun doublon envoyé.')
            return failure('Cet envoi est en cours ou non confirmé. Vérifiez les messages envoyés avant un nouvel essai.',409)
        if item.email_state=='sent' and request.form.get('resend_confirmed')!='1':
            return failure('La facture a déjà été envoyée. Confirmez explicitement le renvoi pour envoyer un second message.',409)
        claimed=PatientInvoice.query.filter(PatientInvoice.id==item.id,PatientInvoice.email_state.notin_(['sending','uncertain'])).update({PatientInvoice.email_state:'sending'},synchronize_session=False)
        if claimed!=1:return failure('Un envoi est en cours ou reste à vérifier dans Gmail.',409)
        delivery=InvoiceDelivery(token=token,invoice_id=item.id,recipient=recipient)
        event(item,'Envoi de facture demandé · '+recipient)
        db.session.add(delivery)
        try:db.session.commit()
        except IntegrityError:return failure('Cette demande d’envoi existe déjà. Rechargez la facture.',409)
        try:
            provider_id=send_invoice(connection=connection,secret=app.secret_key,recipient=recipient,
                pdf=item.pdf_data,number=item.number,message_key='invoice-'+token,
                no_payment=unpack(item.data_json)['patient_cents'] == 0)
        except ReportMailError as error:
            item=db.session.get(PatientInvoice,invoice_id);item.email_state='uncertain'
            event(item,'Envoi de facture non confirmé')
            delivery.status='uncertain';delivery.updated_at=datetime.utcnow();db.session.commit()
            return failure(str(error)+' Vérifiez les messages envoyés avant de réactiver l’envoi.',502)
        item=db.session.get(PatientInvoice,invoice_id);item.email_state='sent';item.last_recipient=recipient;item.last_sent_at=datetime.utcnow()
        event(item,'Facture confiée à Gmail · '+recipient)
        delivery.status='sent';delivery.provider_id=provider_id;delivery.updated_at=datetime.utcnow()
        try:db.session.commit()
        except SQLAlchemyError:return failure('Gmail a accepté le message, mais le suivi local reste à vérifier. Ne renvoyez pas la facture sans vérifier Gmail.',503)
        return jsonify(ok=True,invoice=invoice_payload(item),message='La facture a été confiée à Gmail pour '+recipient+'.')

    @app.post('/admin/appointments/invoices/<invoice_id>/delivery/reset')
    def admin_invoice_delivery_reset(invoice_id):
        denied=authorize(True)
        if denied:return denied
        item=item_or_404(invoice_id,True)
        if item.email_state not in {'sending','uncertain'} or request.form.get('verified_not_sent')!='1':return failure('Vérifiez les messages envoyés avant de réactiver l’envoi.')
        # Pending requests older than two minutes may have lost their response.
        pending=InvoiceDelivery.query.filter_by(invoice_id=item.id).filter(InvoiceDelivery.status.in_(['pending','uncertain'])).all()
        if any(d.status=='pending' and datetime.utcnow()-d.created_at<timedelta(minutes=2) for d in pending):return failure('Attendez la fin de l’envoi en cours.',409)
        for delivery in pending:delivery.status='reviewed';delivery.updated_at=datetime.utcnow()
        event(item,'Envoi réactivé après vérification Gmail')
        item.email_state='idle';db.session.commit()
        return jsonify(ok=True,invoice=invoice_payload(item))

    @app.post('/admin/appointments/invoices/<invoice_id>/payment')
    def admin_invoice_payment(invoice_id):
        denied=authorize(True)
        if denied:return denied
        item=item_or_404(invoice_id,True)
        if item.state!='issued' or stale(item):return failure('Rechargez une facture émise avant de modifier son paiement.',409)
        if request.form.get('received_today') == '1':
            if item.paid_on:
                return failure('Le règlement de cette facture est déjà enregistré.', 409)
            raw = now().date().isoformat()
        else:
            raw = request.form.get('paid_on', '')
        try:paid=date.fromisoformat(raw) if raw else None
        except ValueError:return failure('Date de paiement invalide.')
        if paid and not item.invoice_date<=paid<=now().date():return failure('Le paiement doit se situer entre la date de facture et aujourd’hui.')
        data=unpack(item.data_json)
        if data.get('receipt') in ('sending','uncertain'):return failure('Vérifiez d’abord l’envoi du reçu.',409)
        if not data['patient_cents']:return failure('Aucun montant patient à régler.')
        method=request.form.get('method')
        if paid and method not in METHODS:return failure('Indiquez comment la réception a été vérifiée.')
        if item.paid_on and (secretary() or not reason_note()):
            return failure('Correction réservée au praticien, avec motif.',409)
        if not item.paid_on and not paid:return failure('Indiquez la date de réception.')
        old=payment_label(item.paid_on,data.get('method'))
        if paid==item.paid_on and method==data.get('method'):return failure('Paiement inchangé.')
        item.paid_on=paid
        data.update(method=method if paid else '',receipt='',collection='check' if not paid else data.get('collection','desk'))
        return update(item,data,'Patient '+euro(data['patient_cents'])+' · '+old+' → '+payment_label(paid,method)+reason_note())

    def payment_label(day,method):
        return day.strftime('%d/%m/%Y')+' · '+METHODS.get(method,'Mode non renseigné') if day else 'Non réglé'

    def visible_invoices():
        q=PatientInvoice.query
        return q.filter(~PatientInvoice.context_key.startswith('historical:')) if secretary() else q

    def reason_note():
        reason=request.form.get('reason','').strip()
        if len(reason)>300:abort(400)
        return ' · Motif : '+reason if reason else ''

    def update(item,data,message):
        item.data_json=json.dumps(data,ensure_ascii=False)
        event(item,message)
        try:db.session.commit()
        except StaleDataError:return failure('La facture a changé. Rechargez-la.',409)
        return jsonify(ok=True,invoice=invoice_payload(item))

    @app.get('/admin/appointments/invoices/<invoice_id>/history')
    def invoice_history(invoice_id):
        denied=authorize()
        if denied:return denied
        item=item_or_404(invoice_id)
        entries=BillingEvent.query.filter_by(invoice_id=item.id).order_by(BillingEvent.id.desc()).all()
        versions = [] if secretary() else [
            dict(version=v, url=url_for('admin_invoice_pdf', invoice_id=item.id, version=v))
            for v, in db.session.query(InvoiceDocumentArchive.version).filter_by(invoice_id=item.id).order_by(InvoiceDocumentArchive.version.desc())
        ]
        return jsonify(ok=True,versions=versions,entries=[dict(actor=e.actor,message=e.message,
            stamp=e.stamp.replace(tzinfo=ZoneInfo('UTC')).astimezone(ZoneInfo('Europe/Brussels')).strftime('%d/%m/%Y %H:%M:%S')) for e in entries])

    @app.post('/admin/appointments/invoices/<invoice_id>/flow')
    def invoice_flow(invoice_id):
        denied=authorize(True)
        if denied:return denied
        item=item_or_404(invoice_id,True)
        if stale(item):return failure('La facture a changé. Rechargez-la.',409)
        data=unpack(item.data_json)
        key=request.form.get('field');value=request.form.get('value')
        if key=='performed' and AppointmentTrash.query.filter_by(context_key=item.context_key,restored_at=None).first():
            return failure('Rendez-vous annulé.',409)
        if key=='performed' and item.state=='draft' and value in ('yes','no'):
            if bool(data.get('performed'))==(value=='yes'):return failure('Statut inchangé.')
            if value=='no' and (secretary() or not reason_note()):return failure('Correction réservée au praticien, avec motif.')
            try:day=date.fromisoformat(data['examination_date'])
            except ValueError:return failure('Vérifiez la date.')
            if value=='yes' and day>now().date():return failure('Cet examen est à venir.')
            data[key]=value=='yes'
            return update(item,data,('Examen réalisé' if data[key] else 'Réalisation annulée')+reason_note())
        if item.state!='issued':return failure('Émettez la facture avant le suivi.')
        if key=='insurer' and data['insurance_cents']:
            options,title,old=INSURER,'Mutualité',data.get(key,'pending')
            if (old=='received' or value=='pending') and (secretary() or not reason_note()):
                return failure('Correction réservée au praticien, avec motif.')
        elif key=='collection' and not item.paid_on and data['patient_cents']:
            options,title,old=COLLECTION,'Patient',data.get(key,'desk')
        else:return failure('Action indisponible.')
        if value not in options or value==old:return failure('Choisissez un nouveau statut.')
        data[key]=value
        return update(item,data,title+' · '+options[old]+' → '+options[value]+reason_note())

    @app.post('/admin/appointments/invoices/<invoice_id>/receipt')
    def invoice_receipt(invoice_id):
        denied=authorize(True)
        if denied:return denied
        item=item_or_404(invoice_id,True)
        data=unpack(item.data_json)
        if stale(item) or not item.paid_on or item.state!='issued':
            return failure('Rechargez une facture réglée.',409)
        if data.get('receipt') in ('sending','uncertain'):
            resolution=request.form.get('resolution')
            if secretary() or resolution not in ('sent','idle') or not reason_note() or (
                datetime.utcnow()-datetime.fromisoformat(data['receipt_started'])<timedelta(minutes=2)):
                return failure('Envoi à vérifier dans Gmail par le praticien après deux minutes.',409)
            data['receipt']=resolution
            return update(item,data,'Vérification Gmail · '+('Reçu envoyé' if resolution=='sent' else 'Reçu non envoyé')+reason_note())
        if data.get('receipt')=='sent' or request.form.get('resolution'):return failure('Vérifiez le dernier envoi.',409)
        connection=gmail_connection()
        recipient=request.form.get('recipient','').strip()
        if not connection or not valid_email(recipient) or request.form.get('patient_agreement')!='1':
            return failure('Vérifiez Gmail, le destinataire et l’accord du patient.')
        token=str(uuid.uuid4())
        data.update(receipt='sending',receipt_started=datetime.utcnow().isoformat(),receipt_token=token)
        message=(f"Bonjour,\n\nNous confirmons la réception de {euro(data['patient_cents'])} le "
                 f"{item.paid_on:%d/%m/%Y} pour la facture {item.number}.\nSolde patient : 0,00 EUR.\n\n"
                 +unpack(item.issuer_json)['legal_name'])
        item.data_json=json.dumps(data)
        event(item,'Envoi de reçu demandé · '+recipient)
        try:db.session.commit()
        except StaleDataError:return failure('Rechargez la facture.',409)
        try:
            send_gmail_message(connection=connection,secret=app.secret_key,recipient=recipient,
                subject='Reçu de paiement · '+item.number,body=message,message_key='receipt-'+token)
            state='sent'
        except ReportMailError:state='uncertain'
        db.session.refresh(item,with_for_update=True)
        data=unpack(item.data_json)
        if data.get('receipt_token')!=token or data.get('receipt')!='sending':
            return failure('Vérifiez les messages envoyés.',409)
        data['receipt']=state
        return update(item,data,('Reçu confié à Gmail · ' if state=='sent' else 'Reçu non confirmé · ')+recipient)

    def selected_day():
        try:
            day=date.fromisoformat(request.args.get('date') or now().date().isoformat())
            if not 1900<=day.year<=9998:abort(400)
            return day
        except ValueError:abort(400)

    @app.get('/admin/appointments/desk/slots')
    def reception_slots():
        denied=authorize()
        if denied:return denied
        if not AGENDA_ONLY:abort(404)
        return jsonify(ok=True,slots=[s.isoformat(timespec='minutes') for s in slots(selected_day(),release_in_pairs=False)])

    @app.get('/admin/appointments/desk')
    def reception_day():
        denied=authorize()
        if denied:return denied
        if not AGENDA_ONLY:abort(404)
        day=selected_day();today=now().date()
        rows=sorted(appointment_sources(day=day),key=lambda r:r['starts_at'])
        invoices={i.context_key:i for i in visible_invoices().filter(PatientInvoice.context_key.in_([r['context_key'] for r in rows]))}
        groups={'À facturer':[], 'À vérifier':[], 'Échéance dépassée':[]}
        for row in rows:
            row['moment'] = datetime.fromisoformat(row['starts_at'])
            i=invoices.get(row['context_key'])
            d=unpack(i.data_json) if i else {}
            issued=i and i.state=='issued'
            row.update(item=i,d=d,issued=issued,performed=issued or d.get('performed'))
            if not issued:
                if d.get('performed'):groups['À facturer'].append((i.id,row['patient_name'],row['starts_at'][11:]))
                row['action']='issue' if row['performed'] else ('perform' if day<=today else 'draft')
            else:
                row['patient']='Gratuit' if not d['patient_cents'] else 'Réglé' if i.paid_on else COLLECTION[d.get('collection','desk')]
                row['insurer']=INSURER[d.get('insurer','pending')] if d['insurance_cents'] else 'Sans objet'
                if i.paid_on:
                    row['action']='view' if d.get('receipt')=='sent' else 'review' if d.get('receipt') in ('uncertain','sending') else 'receipt'
                elif not d['patient_cents']:row['action']='view'
                elif d.get('collection')=='later':
                    row['action']='payment' if i.email_state=='sent' else 'mail'
                else:row['action']='payment' if d.get('collection')=='check' else 'qr'
                if (not i.paid_on and d['patient_cents'] and (d.get('collection')!='later' or i.email_state!='sent')
                    or d.get('insurer')=='disputed' or d.get('receipt') in ('uncertain','sending')
                    or i.email_state in ('uncertain','sending')):
                    groups['À vérifier'].append((i.id,row['patient_name'],i.number))
        overdue=visible_invoices().filter(PatientInvoice.state=='issued',PatientInvoice.paid_on.is_(None),
            PatientInvoice.due_date<today).order_by(PatientInvoice.due_date)
        for item in overdue.yield_per(100):
            d=unpack(item.data_json)
            if d['patient_cents']:groups['Échéance dépassée'].append((item.id,d['patient_name'],item.number+' · '+item.due_date.strftime('%d/%m')))
        context=dict(rows=rows,groups=groups,day=day,today=today,prev=day-timedelta(days=1),next_day=day+timedelta(days=1),
            internal_agenda=True,desk_page=True,csrf_token=csrf_token(),billing_choices=INTERNAL_INAMI_CHOICES)
        if request.args.get('fragment')=='1':return jsonify(ok=True,html=render_template('_desk_rows.html',**context))
        return render_template('reception_day.html',**context)
