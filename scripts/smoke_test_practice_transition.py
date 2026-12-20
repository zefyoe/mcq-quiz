"""Closure and clean WIRC deployment checks, using temporary databases only."""
import io
import json
import xml.etree.ElementTree as ET
import os
import subprocess
import sys
import tempfile
import re
from datetime import timedelta
from pathlib import Path

fixture=tempfile.TemporaryDirectory(prefix="practice-transition-")
wirc="--wirc" in sys.argv
uri="sqlite:///"+str(Path(fixture.name)/"preview.db")
os.environ.update(SECRET_KEY="transition-preview-only",PUBLIC_SITE_MODE="active",
    PRACTICE_PROFILE="wirc" if wirc else "legacy",APPOINTMENT_BOOKING_ENABLED="0",
    APPOINTMENT_PRACTICE_ADDRESS="Adresse fictive WIRC" if wirc else "")
if wirc:
    os.environ.update(WIRC_DATABASE_URL=uri,DATABASE_URL=os.environ.get("TEST_LEGACY_DATABASE_URL","sqlite:///unused-former.db"))
else:
    os.environ["DATABASE_URL"]=uri
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import app, db, agenda_now, build_database_uri, appointment_slot_is_open
from models import User, Appointment, AppointmentHold, AppointmentReport, AppointmentPatientDetails, HistoricalDossier, GmailConnection
from practice_settings import PRACTICE_NAME
from radiology_report import create_radiology_report_pdf
from appointment_confirmation import create_appointment_confirmation_pdf
from pypdf import PdfReader

app.config["TESTING"]=True
day=(agenda_now()+timedelta(days=14)).replace(hour=18,minute=30,second=0,microsecond=0)
day+=timedelta(days=(1-day.weekday())%7)
try:
    with app.app_context():
        db.create_all()
        if wirc:
            assert build_database_uri()==uri
            for model in (User,Appointment,AppointmentHold,AppointmentReport,AppointmentPatientDetails,HistoricalDossier,GmailConnection):
                assert model.query.count()==0,model.__name__
        user=User(email="y@bymed.be",is_admin=True);user.set_password("test-password");db.session.add(user)
        if not wirc:
            db.session.add(Appointment(starts_at=day,patient_name="PATIENT ARCHIVE FICTIF",patient_email="",appointment_type="459712",prescription_data=b"ORIGINAL-FICTIF"))
        db.session.commit()
    public=app.test_client();base="https://wirc.be" if wirc else "https://bymed.be"
    page=public.get("/agenda",base_url=base)
    assert page.status_code==200 and '<html lang="fr">' in page.text
    assert "temporairement fermé" in page.text and "La prise de rendez-vous est suspendue" in page.text
    assert "2027" not in page.text and "Gaillait" not in page.text and "Pavillon" not in page.text
    assert "data-slot=" not in page.text and "<form" not in page.text
    assert "PATIENT ARCHIVE" not in page.text and page.headers["Cache-Control"]=="private, no-store"
    booking_phone = "tel:+32469155653" if wirc else "tel:+32456652189"
    assert booking_phone in page.text
    assert ("0469 15 56 53" if wirc else "+32 456 65 21 89") in page.text
    if not wirc:
        assert "wirc.be" not in page.text.lower() and "Woluwe" not in page.text and "Location" not in page.headers
    for route in ("/agenda/hold","/agenda/draft","/agenda/book"):
        response=public.post(route,base_url=base,data={"slot_start":day.isoformat(),"patient_name":"STALE FORM"})
        assert response.status_code==423 and response.json["ok"] is False
        assert "temporairement fermé" in response.json["error"]
    assert public.get("/health",base_url=base).json=={"status":"ok"}
    admin=app.test_client()
    login=admin.post("/login",base_url=base,data={"email":"y@bymed.be","password":"test-password"})
    assert login.status_code==302
    internal=admin.get("/admin/appointments?date="+day.date().isoformat(),base_url=base)
    assert internal.status_code==200 and "Agenda interne" in internal.text
    if wirc:
        assert "WIRC" in internal.text and "PATIENT ARCHIVE" not in internal.text
        login_page = public.get("/login",base_url=base)
        assert PRACTICE_NAME in login_page.text and booking_phone in login_page.text
        for route in ("/anatomy","/core","/register","/admin/database","/admin/users","/admin/payments"):
            assert admin.get(route,base_url=base).status_code==404,route
        assert public.get("/",base_url=base).headers["Location"]=="/agenda"
        assert admin.get("/",base_url=base).headers["Location"]=="/admin/appointments"
        with app.test_request_context(base_url=base):
            assert app.session_interface.get_cookie_domain(app) is None
        # Distinct setting is required, including when old DATABASE_URL exists.
        with __import__('unittest.mock',fromlist=['patch']).patch.dict(os.environ,{"WIRC_DATABASE_URL":""}):
            try: build_database_uri()
            except RuntimeError: pass
            else: raise AssertionError("WIRC silently fell back to the former database")
        pdf=create_radiology_report_pdf(patient_name="PATIENT FICTIF WIRC",examination="Examen fictif",starts_at=day,
            report_date=day.date(),report_text="Rapport fictif.",radiologist="Dr Test",practice_address="Adresse fictive WIRC")
        report=PdfReader(io.BytesIO(pdf));text="\n".join(p.extract_text() for p in report.pages)
        assert PRACTICE_NAME in text and "Gaillait" not in text and "BYMED" not in text
        confirmation=PdfReader(io.BytesIO(create_appointment_confirmation_pdf(patient_name="PATIENT FICTIF WIRC",starts_at=day,
            examination="Examen fictif",practice_address="Adresse fictive WIRC")))
        assert "WIRC" in confirmation.pages[0].extract_text() and confirmation.metadata.author==PRACTICE_NAME
        assert "0469 15 56 53" in confirmation.pages[0].extract_text()
        assert confirmation.pages[0]["/Annots"][0].get_object()["/A"]["/URI"] == booking_phone
        # WIRC opens Thursday mornings with ten-minute visits.
        thursday=(day+timedelta(days=2)).replace(hour=8,minute=0)
        with app.app_context():
            assert all(appointment_slot_is_open(thursday+timedelta(minutes=10*i)) for i in range(24))
            assert not appointment_slot_is_open(thursday.replace(hour=12))
            assert not appointment_slot_is_open(day)
            assert not appointment_slot_is_open(day+timedelta(days=4))
        assert public.get("/echographies",base_url=base).status_code==404
        assert "<loc>" not in public.get("/sitemap.xml",base_url=base).text
        app.config["APPOINTMENT_BOOKING_ENABLED"]=True
        assert public.get("/",base_url=base).status_code==301
        robots=public.get("/robots.txt",base_url=base)
        assert robots.mimetype=="text/plain" and "Sitemap: https://wirc.be/sitemap.xml" in robots.text
        sitemap=public.get("/sitemap.xml",base_url=base)
        assert sitemap.mimetype=="application/xml"
        locations=[item.text for item in ET.fromstring(sitemap.data).findall("./{*}url/{*}loc")]
        assert locations==["https://wirc.be/agenda","https://wirc.be/echographies"]
        for path in ("/login","/admin/appointments","/agenda/annuler","/agenda?success=1","/agenda?fragment=1"):
            assert "noindex" in public.get(path,base_url=base).headers["X-Robots-Tag"]
        for path in ("/agenda?date=2027-01-07","/echographies"):
            result=public.get(path,base_url=base)
            assert result.status_code==200 and "X-Robots-Tag" not in result.headers
            canonical="https://wirc.be"+path.split("?")[0]
            assert f'<link rel="canonical" href="{canonical}">' in result.text
            graph=json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>',result.text)[1])["@graph"]
            clinic=next(node for node in graph if node["@type"]=="MedicalClinic")
            assert clinic["telephone"]==booking_phone[4:] and graph[-1]["url"]==canonical
            if path=="/echographies":
                assert len(clinic["availableService"])==11 and 'href="/agenda"' in result.text
            else:
                assert 'href="/echographies"' in result.text and 'rel="nofollow" href="/agenda?date=' in result.text
        # WIRC starts on 3 December. Neither crafted requests nor an explicit
        # older-week URL may book the earlier Thursday, even with an override.
        from datetime import datetime
        from unittest.mock import patch
        from models import AppointmentSlotOverride
        with patch("wirc_search.practice_address",return_value="Centre Médical Azalys, Lenneke Marelaan 12, 1932 Woluwe-Saint-Étienne"):
            for path in ("/agenda","/echographies"):
                page=public.get(path,base_url=base).text
                assert "destination=50.8560645,4.4494562" in page and "daddr=50.8560645,4.4494562" in page
                assert "GeoCoordinates" in page and "hasMap" in page and "Accès et stationnement" in page
            assert 'id="exam-search"' in page
        with patch('app.agenda_now',return_value=datetime(2026,11,14,9,0)):
            first_page=public.get('/agenda',base_url=base).text
            assert 'data-first-time="2026-12-03T08:00"' in first_page
            assert 'id="change-time"' in first_page and "GeoCoordinates" not in first_page
            assert 'value="2026-12-03"' in admin.get('/admin/appointments',base_url=base).text
            with app.app_context():
                closures=[AppointmentSlotOverride(starts_at=datetime(2026,12,3,8)+timedelta(minutes=i*10),
                                                  is_open=False) for i in range(24)]
                db.session.add_all(closures);db.session.commit()
                next_week=public.get('/agenda',base_url=base).text
                assert 'data-first-time="2026-12-10T08:00"' in next_week and 'data-week="2026-12-07"' in next_week
                special=AppointmentSlotOverride(starts_at=datetime(2026,12,5,11),is_open=True)
                db.session.add(special);db.session.commit()
                assert 'data-first-time="2026-12-05T11:00"' in public.get('/agenda?fragment=1',base_url=base).text
                for override in closures+[special]:
                    db.session.delete(override)
                db.session.commit()
        early=datetime(2026,11,26,8,0)
        with app.app_context():
            db.session.add(AppointmentSlotOverride(starts_at=early,is_open=True));db.session.commit()
            assert not appointment_slot_is_open(early)
            db.session.delete(db.session.get(AppointmentSlotOverride,early));db.session.commit()
        early_page=public.get('/agenda?date=2026-11-26',base_url=base)
        assert 'data-slot=' not in early_page.text and 'data-slot-choice=' not in early_page.text
        early_csrf=re.search(r'name="csrf_token" value="([^"]+)"',early_page.text)[1]
        assert public.post('/agenda/book',base_url=base,data=dict(csrf_token=early_csrf,
            slot_start=early.isoformat(),patient_name='Patient Trop Tot',inami_code='459712')).status_code==400
        week_url = "/agenda?date=" + thursday.date().isoformat()
        mode_url = "/admin/appointments/availability/mode"
        def visible_slots():
            return re.findall(r'data-slot="([^"]+)"', public.get(week_url, base_url=base).text)
        def slot(index):
            return (thursday + timedelta(minutes=10 * index)).isoformat(timespec="minutes")
        def set_mode(mode):
            return admin.post(mode_url, base_url=base,
                data=dict(csrf_token=admin_csrf, release_in_pairs=mode),
                headers={"X-Requested-With": "XMLHttpRequest"})
        with admin.session_transaction(base_url=base) as session:
            admin_csrf = session["agenda_token"]
        assert public.post(mode_url, base_url=base).status_code == 302
        assert admin.post(mode_url, base_url=base, data={"release_in_pairs": "1"}).status_code == 400
        assert set_mode("invalid").status_code == 400
        assert visible_slots() == [slot(i) for i in range(24)]
        assert 'role="switch" aria-checked="false"' in internal.text
        assert 'id="public-booking-mode"' not in public.get(week_url, base_url=base).text
        booking = dict(csrf_token=early_csrf, patient_name="Patient Fictif", inami_code="459712")
        assert public.post("/agenda/book", base_url=base, data=dict(booking, slot_start=slot(12))).status_code == 200
        assert slot(12) not in visible_slots()
        assert set_mode("1").json["release_in_pairs"] is True
        assert 'role="switch" aria-checked="true"' in admin.get("/admin/appointments", base_url=base).text
        assert public.post("/agenda/hold", base_url=base, data=dict(booking, slot_start=slot(2))).status_code == 409
        assert public.post("/agenda/book", base_url=base, data=dict(booking, slot_start=slot(2))).status_code == 409
        assert public.post("/agenda/hold", base_url=base, data=dict(booking, slot_start=slot(1))).status_code == 200
        assert visible_slots() == [slot(0)]
        assert set_mode("0").json["release_in_pairs"] is False
        with app.app_context():
            db.session.add(AppointmentSlotOverride(starts_at=thursday + timedelta(minutes=40), is_open=False))
            db.session.commit()
        assert visible_slots() == [slot(i) for i in range(24) if i not in {1, 4, 12}]
        assert public.post("/agenda/book", base_url=base, data=dict(booking, slot_start=slot(4))).status_code == 400
        assert set_mode("1").json["release_in_pairs"] is True
        assert public.post("/agenda/book", base_url=base, data=dict(booking, slot_start=slot(0))).status_code == 200
        assert visible_slots() == [slot(2), slot(3)]
        with app.app_context():
            Appointment.query.delete()
            AppointmentHold.query.delete()
            AppointmentSlotOverride.query.delete()
            db.session.commit()

        opened=public.get(week_url,base_url=base)
        assert opened.status_code==200 and 'Choisissez une disponibilité' in opened.text
        assert opened.text.count(f'href="{booking_phone}"') == 2
        assert re.findall(r'data-slot="([^"]+)"',opened.text)==[
            thursday.isoformat(timespec="minutes"),(thursday+timedelta(minutes=10)).isoformat(timespec="minutes")]
        assert 'Adresse fictive WIRC' in opened.text and '18:30' not in opened.text
        assert 'Gaillait' not in opened.text and 'Pavillon' not in opened.text
        assert 'Woluwe Imaging Radiology' in opened.text
        assert 'Premières consultations' not in opened.text and '<aside class="agenda-rail"' in opened.text
        assert '>Créneaux</span>' not in opened.text and '>Accès</span>' not in opened.text
        assert 'Après-midi' in opened.text and '12:00–20:00' in opened.text
        # An exceptional afternoon opened internally must never be labelled shut.
        afternoon=thursday.replace(hour=13)
        with app.app_context():
            db.session.add(AppointmentSlotOverride(starts_at=afternoon,is_open=True));db.session.commit()
        assert '12:00–20:00' not in public.get('/agenda?date='+thursday.date().isoformat(),base_url=base).text
        with app.app_context():
            db.session.delete(db.session.get(AppointmentSlotOverride,afternoon));db.session.commit()
        assert 'name="insurance_status"' not in opened.text
        assert 'Statut du patient<select name="insurance_status"' not in internal.text
        partial = public.get(week_url + "&fragment=1", base_url=base)
        assert 'booking-form' not in partial.text and 'data-slot-choice=' not in opened.text
        assert re.findall(r'data-slot="([^"]+)"', partial.text) == visible_slots()
        csrf=re.search(r'name="csrf_token" value="([^"]+)"',opened.text)[1]
        booked=public.post('/agenda/book',base_url=base,data=dict(csrf_token=csrf,slot_start=thursday.isoformat(),
            patient_name='PATIENT FICTIF WIRC',inami_code='459712'))
        assert booked.status_code==200 and booked.mimetype=='application/pdf'
        conflict = public.post('/agenda/book', base_url=base, data=dict(csrf_token=csrf,
            slot_start=thursday.isoformat(), patient_name='AUTRE PATIENT', inami_code='459712'))
        assert conflict.status_code == 409 and conflict.json['slot_unavailable']
        assert 'Adresse fictive WIRC' in PdfReader(io.BytesIO(booked.data)).pages[0].extract_text()
        assert 'PATIENT FICTIF WIRC' not in public.get('/agenda?date='+thursday.date().isoformat(),base_url=base).text
        with app.app_context():
            record=Appointment.query.one();assert record.starts_at==thursday and record.duration_minutes==10
            assert record.insurance_status is None
            db.session.delete(record);db.session.commit()
            # The one-time credential transfer preserves password hashes only
            # for the two allowlisted admins, rejects other users, and is safe
            # to repeat. Patient records and Gmail connections stay empty.
            from scripts.transfer_practice_admins import import_accounts,PURPOSE
            from cryptography.fernet import Fernet
            import json
            key=Fernet.generate_key();cipher=Fernet(key)
            original_hash=User.query.filter_by(email='y@bymed.be').one().password_hash
            def envelope(accounts):
                return cipher.encrypt(json.dumps(dict(purpose=PURPOSE,accounts=accounts)).encode()).decode()
            accounts=[dict(email=email,password_hash=original_hash) for email in ('y@bymed.be','ybahkani@gmail.com')]
            try:
                import_accounts(key,envelope([dict(email='unapproved@example.invalid',password_hash=original_hash)]))
            except ValueError: pass
            else: raise AssertionError('Unapproved account was imported')
            assert import_accounts(key,envelope(accounts))==['y@bymed.be','ybahkani@gmail.com']
            assert import_accounts(key,envelope(accounts))==['y@bymed.be','ybahkani@gmail.com']
            assert User.query.count()==2 and all(u.check_password('test-password') and u.is_admin for u in User.query.all())
            assert GmailConnection.query.count()==0 and Appointment.query.count()==0
        assert set_mode("0").json["release_in_pairs"] is False
    else:
        assert "PATIENT ARCHIVE FICTIF" in internal.text
    with app.app_context():
        assert Appointment.query.count()==(0 if wirc else 1)
        assert AppointmentHold.query.count()==0 and AppointmentReport.query.count()==0
        if not wirc:
            assert Appointment.query.one().prescription_data==b"ORIGINAL-FICTIF"
    print("PASS: "+("isolated empty WIRC database, French branding/PDFs, host-only sessions and agenda-only routes" if wirc else "French closure without date/link/redirect, blocked stale booking writes and intact internal records"),flush=True)
    if not wirc and "--serve" not in sys.argv:
        result=subprocess.run([sys.executable,__file__,"--wirc"],env=dict(os.environ,TEST_LEGACY_DATABASE_URL=uri))
        assert result.returncode==0
        with app.app_context():assert Appointment.query.one().patient_name=="PATIENT ARCHIVE FICTIF"
    if "--serve" in sys.argv:
        app.run(host="127.0.0.1",port=5058,debug=False)
finally:
    with app.app_context():db.session.remove();db.engine.dispose()
    fixture.cleanup()
