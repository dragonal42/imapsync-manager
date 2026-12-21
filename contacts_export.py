"""Conservative local contact extraction with vCard and Outlook CSV exports."""
import csv
import io
import re
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser

from sender_rules import EMAIL

MAX_CONTACTS = 5000
CONTACT_FIELDS = ("display_name", "first_name", "last_name", "company", "email", "phone")


def clean(value, limit=200):
    return " ".join(str(value).replace("\x00", "").split())[:limit]


def clean_name(name):
    name = clean(name)
    pairs = {"'": "'", '"': '"', '«': '»', '“': '”', '‘': '’'}
    while len(name) >= 2 and pairs.get(name[0]) == name[-1]:
        name = name[1:-1].strip()
    return name


def name_fields(name):
    name = clean_name(name)
    first, last = "", ""
    # Only explicit surname-first notation supplies structured names automatically.
    if name.count(",") == 1:
        last, first = (clean_name(part) for part in name.split(",", 1))
    return {"display_name": name, "first_name": first, "last_name": last}


def recipients(raw, excluded):
    message = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    found = {}
    for header in message.get_all("To", []):
        try:
            addresses = header.addresses
        except (ValueError, AttributeError):
            continue
        for address in addresses:
            email = address.addr_spec.lower()
            if len(email) <= 254 and EMAIL.fullmatch(email) and email not in excluded:
                found[email] = dict(email=email, company="", phone="", source="En-tête To",
                                    **name_fields(address.display_name))
    return found


def merge_contacts(target, additions):
    for email, contact in additions.items():
        if email not in target:
            if len(target) >= MAX_CONTACTS:
                raise ValueError("Trop de contacts : réduisez le nombre de messages examinés.")
            target[email] = dict(contact)
        else:
            changed = False
            for key in CONTACT_FIELDS:
                if not target[email].get(key) and contact.get(key):
                    target[email][key] = contact[key]
                    changed = True
            if changed and contact.get("source") not in target[email].get("source", ""):
                target[email]["source"] = clean(target[email].get("source", "") + " ; " + contact.get("source", ""))


def unescape_vcard(value):
    return re.sub(r"\\([nN,;\\])", lambda m: "\n" if m[1].lower() == "n" else m[1], value)


def split_vcard(value):
    return [unescape_vcard(part) for part in re.split(r"(?<!\\);", value)]


def card_contacts(text, wanted):
    text = re.sub(r"\r?\n[ \t]", "", text)
    found = {}
    for block in re.findall(r"(?ims)^BEGIN:VCARD\r?\n(.*?)^END:VCARD", text)[:100]:
        data = {}
        for line in block.splitlines():
            if ":" not in line:
                continue
            prop, value = line.split(":", 1)
            # Ignore legacy encoded fields rather than guessing their character set.
            if "ENCODING=" in prop.upper():
                continue
            key = prop.split(";", 1)[0].split(".")[-1].upper()
            data.setdefault(key, []).append(value)
        emails = {unescape_vcard(value).strip().lower() for value in data.get("EMAIL", [])}
        for email in emails & wanted:
            row = dict(email=email, company="", phone="", source="vCard jointe",
                       **name_fields(unescape_vcard(data.get("FN", [""])[0])))
            if data.get("N"):
                parts = split_vcard(data["N"][0])
                row["last_name"] = clean_name(parts[0])
                row["first_name"] = clean_name(parts[1]) if len(parts) > 1 else ""
            if data.get("ORG"):
                row["company"] = clean(" ".join(split_vcard(data["ORG"][0])))
            if data.get("TEL"):
                number = re.sub(r"^tel:", "", data["TEL"][0], flags=re.I)
                if re.fullmatch(r"[+\d() .-]{5,50}", number):
                    row["phone"] = number
            merge_contacts(found, {email: row})
    return found


class SignatureText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.lines, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.skip += 1
        if not self.skip and tag in {"p", "div", "br", "tr", "li"}:
            self.lines.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self.skip:
            self.skip -= 1
        if not self.skip and tag in {"p", "div", "tr", "li"}:
            self.lines.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.lines.append(data)


def signature_contacts(text, wanted):
    found = {}
    # Only use a short paragraph identifying exactly one target email.
    # Do not scan an arbitrary whole quoted conversation for phone numbers.
    for block in re.split(r"\n\s*\n", text):
        lines = [line.lstrip(" >\t") for line in block.splitlines()]
        if not 2 <= len(lines) <= 12:
            continue
        emails = {m.lower() for m in re.findall(r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}", block)}
        if len(emails) != 1 or not emails <= wanted:
            continue
        email = next(iter(emails))
        # A To/From routing block is not a contact signature.
        if any(re.match(r"(?i)^(?:from|de|to|à|cc|bcc|subject|objet)\s*:", line) for line in lines):
            continue
        row = dict(email=email, company="", phone="", source="Signature avec email explicite",
                   display_name="", first_name="", last_name="")
        for line in lines:
            label = re.match(r"(?i)^(prénom|prenom|first name|nom|last name)\s*:\s*(.+)$", line)
            if label:
                row["first_name" if label[1].lower() in {"prénom", "prenom", "first name"} else "last_name"] = clean(label[2])
            match = re.match(r"(?i)^(?:société|societe|company|organisation|organization)\s*:\s*(.+)$", line)
            if match:
                row["company"] = clean(match[1])
            match = re.match(r"(?i)^(?:tél(?:éphone)?|tel(?:ephone)?|phone|mobile|portable)\.?\s*:\s*([+\d() .-]{5,50})$", line)
            if match and 7 <= len(re.sub(r"\D", "", match[1])) <= 15:
                row["phone"] = clean(match[1], 50)
        if row["company"] or row["phone"]:
            merge_contacts(found, {email: row})
    return found


def enrich_contacts(raw, wanted):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    found = {}
    own = parseaddr(message.get("From", ""))[1].lower()
    wanted = set(wanted) - {own}
    parts = list(message.walk())[:100]
    for part in parts:
        content_type = part.get_content_type()
        is_card = content_type in {"text/vcard", "text/x-vcard"} or str(part.get_filename() or "").lower().endswith(".vcf")
        if not is_card and content_type not in {"text/plain", "text/html"}:
            continue
        if part.get_content_disposition() == "attachment" and not is_card:
            continue
        payload = part.get_payload(decode=True) or b""
        if len(payload) > 262144:
            continue
        try:
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        if is_card:
            merge_contacts(found, card_contacts(text, wanted))
        else:
            if content_type == "text/html":
                parser = SignatureText()
                parser.feed(text)
                text = "".join(parser.lines)
            merge_contacts(found, signature_contacts(text, wanted))
    return found


def validate_contacts(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CONTACTS:
        raise ValueError("Sélectionnez entre 1 et 5 000 contacts.")
    result, emails = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Contact invalide.")
        contact = {}
        for field in CONTACT_FIELDS:
            value = row.get(field, "")
            limit = 254 if field == "email" else 200
            if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise ValueError("Un champ contient des caractères interdits ou dépasse la longueur autorisée.")
            contact[field] = clean_name(value) if field in {"display_name", "first_name", "last_name"} else value.strip()
        email = contact["email"].lower()
        if not EMAIL.fullmatch(email) or email in emails:
            raise ValueError("Adresse email invalide ou dupliquée.")
        contact["email"] = email
        emails.add(email)
        result.append(contact)
    return result


def vcards(rows):
    def escape(value):
        return value.replace("\\", "\\\\").replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,")

    def fold(line):
        result, chunk, size = [], "", 0
        for character in line:
            length = len(character.encode("utf-8"))
            if size + length > 75:
                result.append(chunk)
                chunk, size = " ", 1
            chunk += character
            size += length
        return "\r\n".join(result + [chunk])

    lines = []
    for row in validate_contacts(rows):
        name = row["display_name"] or " ".join(filter(None, (row["first_name"], row["last_name"]))) or row["email"]
        lines += ["BEGIN:VCARD", "VERSION:4.0", "FN:" + escape(name)]
        first = row["first_name"] or (name if not row["last_name"] else "")
        lines.append("N:" + escape(row["last_name"]) + ";" + escape(first) + ";;;")
        lines.append("EMAIL:" + escape(row["email"]))
        if row["company"]:
            lines.append("ORG:" + escape(row["company"]))
        if row["phone"]:
            lines.append("TEL;VALUE=text:" + escape(row["phone"]))
        lines.append("END:VCARD")
    return ("\r\n".join(fold(line) for line in lines) + "\r\n").encode("utf-8")


def outlook_csv(rows):
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(["First Name", "Last Name", "E-mail Address", "E-mail Display Name", "Company", "Mobile Phone"])
    for row in validate_contacts(rows):
        name = row["display_name"] or " ".join(filter(None, (row["first_name"], row["last_name"]))) or row["email"]
        first = row["first_name"]
        if not first and not row["last_name"]:
            first = name
        writer.writerow([first, row["last_name"], row["email"], name, row["company"], row["phone"]])
    return output.getvalue().encode("utf-8-sig")
