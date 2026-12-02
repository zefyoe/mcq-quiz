"""Generate EPC transfer instructions locally from private billing settings."""
from hashlib import sha256
from io import BytesIO

from PIL import Image
from reportlab.graphics.barcode import qrencoder

# Check the account from the supplied code without publishing the bank details.
ACCOUNT_DIGEST = "7f7b2b1b4836410b06367640be21c91d6465fb1dc67aa1e983a7fd27f54f0ab8"


def payment_account_error(issuer):
    iban = issuer.get("iban", "").replace(" ", "").upper()
    if sha256(iban.encode()).hexdigest() != ACCOUNT_DIGEST:
        return "QR indisponible. Vérifiez que l’IBAN du cabinet correspond au compte du QR fourni."
    name = issuer.get("account_holder", "").strip()
    if not name or len(name) > 70 or not name.isprintable():
        return "Vérifiez le titulaire du compte dans les paramètres (70 caractères maximum)."
    return ""


def transfer_png(issuer, cents, reference):
    if payment_account_error(issuer) or not 0 < cents <= 1000000:
        raise ValueError("Coordonnées ou montant invalides.")
    if not reference.isprintable() or not 1 <= len(reference) <= 140:
        raise ValueError("Communication invalide.")
    payload = "\n".join((
        "BCD", "002", "1", "SCT", "", issuer["account_holder"].strip(),
        issuer["iban"].replace(" ", "").upper(), f"EUR{cents // 100}.{cents % 100:02d}",
        "", "", reference,
    )).encode("utf-8")
    if len(payload) > 331:
        raise ValueError("Les coordonnées dépassent la capacité du QR.")
    qr = qrencoder.QRCode(None, qrencoder.QRErrorCorrectLevel.M)
    qr.addData(qrencoder.QR8bitByte(payload))
    qr.make()
    # Keep a four-module white margin on every side on screen and in print.
    size = qr.moduleCount + 8
    image = Image.new("1", (size, size), 1)
    pixels = image.load()
    for y, row in enumerate(qr.modules):
        for x, dark in enumerate(row):
            if dark:
                pixels[x + 4, y + 4] = 0
    output = BytesIO()
    image.resize((size * 12, size * 12), Image.Resampling.NEAREST).save(output, "PNG")
    return output.getvalue()
