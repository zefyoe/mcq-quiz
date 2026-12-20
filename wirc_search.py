"""Public WIRC discovery. No request URLs, patient data or live slots in metadata."""
from urllib.parse import quote

from flask import Response, abort, render_template, request, url_for

from practice_settings import APPOINTMENT_PHONE, APPOINTMENT_PHONE_URI, practice_address

ORIGIN = "https://wirc.be"
PAGES = ("public_agenda", "public_exams")


def search_metadata(endpoint, groups):
    guide = endpoint == "public_exams"
    url = ORIGIN + url_for(endpoint)
    title = ("Échographies et Doppler au Centre Médical Azalys | WIRC" if guide else
             "Échographie à Woluwe-Saint-Étienne (Zaventem) | WIRC")
    description = ("Retrouvez les examens proposés par WIRC à Woluwe-Saint-Étienne, les informations pour réserver "
                   "et l’accès au Centre Médical Azalys près du métro Alma." if guide else
                   f"Prenez rendez-vous pour une échographie ou un Doppler au Centre Médical Azalys "
                   f"à Woluwe-Saint-Étienne. Réservez en ligne ou appelez le {APPOINTMENT_PHONE}.")
    location = practice_address()
    address = location
    parts = location.split(", ")
    if len(parts) == 3:
        postcode, _, town = parts[2].partition(" ")
        if postcode.isdigit() and town:
            address = {"@type": "PostalAddress", "streetAddress": parts[1], "postalCode": postcode,
                       "addressLocality": town, "addressCountry": "BE"}
    clinic = {
        "@type": "MedicalClinic", "@id": ORIGIN + "/#cabinet",
        "name": "WIRC · Woluwe Imaging Radiology", "alternateName": "WIRC",
        "url": ORIGIN + url_for("public_agenda"), "address": address,
        "telephone": APPOINTMENT_PHONE_URI.removeprefix("tel:"),
        "logo": ORIGIN + "/static/branding/wirc.svg",
        "openingHoursSpecification": [{"@type": "OpeningHoursSpecification",
            "dayOfWeek": "https://schema.org/Thursday", "opens": "08:00", "closes": "12:00"}],
    }
    destination = quote(location, safe="")
    azalys = "lenneke marelaan 12" in [part.casefold() for part in parts]
    if azalys:
        clinic["geo"] = {"@type": "GeoCoordinates", "latitude": 50.8560645, "longitude": 4.4494562}
        clinic["hasMap"] = "https://www.google.com/maps?cid=17934865716067217230"
        destination = f'{clinic["geo"]["latitude"]},{clinic["geo"]["longitude"]}'
    if guide:
        clinic["availableService"] = [{"@type": "DiagnosticProcedure", "name": label}
                                      for _, entries in groups for _, label in entries]
    site = {"@type": "WebSite", "@id": ORIGIN + "/#website", "url": ORIGIN + "/",
            "name": "WIRC", "alternateName": "Woluwe Imaging Radiology", "inLanguage": "fr-BE"}
    page = {"@type": "WebPage", "url": url, "name": title, "description": description,
            "inLanguage": "fr-BE", "isPartOf": {"@id": site["@id"]}, "about": {"@id": clinic["@id"]}}
    return dict(title=title, description=description, url=url,
                azalys=azalys, maps="https://www.google.com/maps/dir/?api=1&destination=" + destination,
                apple="https://maps.apple.com/?daddr=" + destination,
                graph={"@context": "https://schema.org", "@graph": [site, clinic, page]})


def register_wirc_search(app, groups):
    @app.get("/robots.txt")
    def wirc_robots():
        return Response(f"User-agent: *\nAllow: /\nSitemap: {ORIGIN}/sitemap.xml\n", mimetype="text/plain")

    @app.get("/sitemap.xml")
    def wirc_sitemap():
        pages = PAGES if app.config["APPOINTMENT_BOOKING_ENABLED"] else ()
        entries = "".join(f"<url><loc>{ORIGIN}{url_for(endpoint)}</loc></url>" for endpoint in pages)
        return Response('<?xml version="1.0" encoding="UTF-8"?>\n'
                        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                        + entries + '</urlset>', mimetype="application/xml")

    @app.get("/echographies")
    def public_exams():
        if not app.config["APPOINTMENT_BOOKING_ENABLED"]:
            abort(404)
        return render_template("public_exams.html", appointment_groups=groups,
                               seo=search_metadata("public_exams", groups))

    @app.after_request
    def search_visibility(response):
        if request.endpoint in {"static", "wirc_robots", "wirc_sitemap"} or request.path == "/":
            return response
        # Week views share the main canonical. Fragments, confirmations and
        # account pages must never appear as standalone results.
        if (request.endpoint not in PAGES or not app.config["APPOINTMENT_BOOKING_ENABLED"]
                or "fragment" in request.args or "success" in request.args):
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response
