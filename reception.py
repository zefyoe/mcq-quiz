"""WIRC desk access. A temporary grant cannot access patient or billing data."""
import secrets
from datetime import datetime, timedelta
from flask import abort, request, session, redirect, render_template, url_for
from flask_login import current_user, logout_user
from models import db, User, ReceptionGrant, BillingEvent
from practice_settings import AGENDA_ONLY

EMAIL = 'sec@wirc.be'
DESK = frozenset(('reception_day', 'reception_slots', 'admin_move_appointment',
    'admin_trash_appointment', 'admin_book_appointment', 'admin_invoice_list',
    'admin_payment_qr', 'admin_invoice_tariff', 'admin_invoice_patient_search',
    'admin_invoice_create', 'admin_invoice_detail', 'admin_invoice_issue',
    'admin_invoice_pdf', 'admin_invoice_email', 'admin_invoice_payment',
    'invoice_history', 'invoice_flow', 'invoice_receipt'))


def secretary(user=current_user):
    return AGENDA_ONLY and user.is_authenticated and user.email.lower() == EMAIL


def grant_for(user):
    grant = db.session.get(ReceptionGrant, user.id)
    if grant and grant.generation and (not grant.expires or grant.expires > datetime.utcnow()):
        return grant


def event(item, message):
    db.session.add(BillingEvent(invoice_id=item.id if item else None,
        actor=current_user.email, message=message))


def guard_session():
    grant = grant_for(current_user)
    if not grant or session.get('reception_generation') != grant.generation:
        logout_user()
        session.clear()
        return redirect(url_for('login'))
    if request.endpoint in ('static','logout','health'):
        return
    if grant.expires:
        if request.endpoint != 'reception_password':
            return redirect(url_for('reception_password'))
        return
    if request.path in ('/', '/admin','/login','/admin/appointments') and request.method=='GET':
        return redirect(url_for('reception_day'))
    if request.endpoint not in DESK:
        abort(403)


def register_access(app, admin_required, csrf_token, ensure_schema):
    def check():
        if not AGENDA_ONLY: abort(404)
        if request.method=='POST' and not secrets.compare_digest(request.form.get('csrf_token',''),csrf_token()):
            abort(400)

    @app.route('/admin/appointments/access', methods=['GET','POST'])
    def reception_access():
        denied=admin_required()
        if denied:return denied
        check()
        ensure_schema()
        user=User.query.filter_by(email=EMAIL).with_for_update().first()
        code=None
        if request.method=='POST':
            action=request.form.get('action')
            if action not in ('invite','disable','delegate','revoke'):abort(400)
            if not user:
                if action!='invite':abort(400)
                user=User(email=EMAIL,name='Secrétariat',is_admin=False)
                user.set_password(secrets.token_urlsafe(32))
                db.session.add(user)
                db.session.flush()
            grant=db.session.get(ReceptionGrant,user.id,with_for_update=True)
            if not grant:
                grant=ReceptionGrant(user_id=user.id,generation='')
                db.session.add(grant)
            if action in ('invite','disable'):
                grant.sender_id=None
                grant.generation=secrets.token_hex(32) if action=='invite' else ''
                grant.expires=datetime.utcnow()+timedelta(hours=24)
                code=secrets.token_urlsafe(18) if action=='invite' else None
                user.set_password(code or secrets.token_urlsafe(32))
            else:
                grant.sender_id=current_user.id if action=='delegate' else None
            event(None,EMAIL+' · '+{'invite':'Invitation créée','disable':'Accès retiré',
                'delegate':'Envoi Gmail délégué','revoke':'Délégation retirée'}[action])
            db.session.commit()
        grant=grant_for(user) if user else None
        sender=db.session.get(User,grant.sender_id) if grant and grant.sender_id else None
        return render_template('reception_access.html',grant=grant,code=code,sender=sender,csrf_token=csrf_token())

    @app.route('/admin/appointments/activation', methods=['GET','POST'])
    def reception_password():
        check()
        if not secretary():abort(403)
        grant=ReceptionGrant.query.filter_by(user_id=current_user.id).populate_existing().with_for_update().first()
        if not grant or not grant.expires or grant.expires<=datetime.utcnow() or grant.generation!=session.get('reception_generation'):
            abort(403)
        error=''
        if request.method=='POST':
            pw=request.form.get('password','')
            if not 14<=len(pw.strip())<=256 or pw!=request.form.get('confirm') or current_user.check_password(pw):
                error='Choisissez un nouveau mot de passe de 14 caractères minimum et confirmez-le.'
            else:
                current_user.set_password(pw)
                grant.generation=secrets.token_hex(32)
                grant.expires=None
                event(None,'Accès personnel activé')
                db.session.commit()
                session['reception_generation']=grant.generation
                return redirect(url_for('reception_day'))
        return render_template('reception_access.html',activation=True,error=error,csrf_token=csrf_token())
