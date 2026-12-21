"""Read-only recipient inventory from the newest messages in the Sent folder."""
import asyncio
from base64 import b64decode
import imaplib
import re
import ssl
from email import policy
from email.parser import BytesParser

from ai_preprocessing import PreprocessingError, quote_mailbox
from sender_rules import EMAIL
from contacts_export import recipients, enrich_contacts, merge_contacts


def addresses_from_header(raw):
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
        result = set()
        for header in message.get_all('To', []):
            for address in header.addresses:
                value = address.addr_spec.lower()
                if len(value) <= 254 and EMAIL.fullmatch(value):
                    result.add(value)
        return result
    except (ValueError, TypeError, AttributeError):
        return set()


def sent_mailbox(entries):
    """Prefer the server's special-use Sent folder; preserve wire UTF-7 names."""
    names, special = [], []
    for entry in entries:
        if not entry:
            continue
        raw = entry[0] if isinstance(entry, tuple) else entry
        match = re.fullmatch(rb'\(([^)]*)\) (NIL|"(?:[^"\\]|\\.)*") (.+)', raw)
        if not match:
            raise PreprocessingError('Réponse LIST illisible : choisissez le dossier Envoyés manuellement.')
        flags = match[1].upper().split()
        if b'\\NOSELECT' in flags:
            continue
        name = entry[1] if isinstance(entry, tuple) else match[3]
        if not isinstance(entry, tuple) and name.startswith(b'"') and name.endswith(b'"'):
            name = re.sub(rb'\\(.)', rb'\1', name[1:-1])
        name = name.decode('ascii')
        names.append(name)
        if b'\\SENT' in flags:
            special.append(name)
    if len(special) == 1:
        return special[0]
    if len(special) > 1:
        raise PreprocessingError('Plusieurs dossiers Envoyés déclarés : désactivez la détection et choisissez le nom IMAP exact.')
    for candidate in ('INBOX.Sent', 'Sent', '[Gmail]/Sent Mail', 'Sent Items'):
        if candidate in names:
            return candidate
    raise PreprocessingError('Dossier Envoyés non identifié : désactivez la détection et saisissez le nom IMAP exact.')


async def extract_senders(account, whitelist, active, progress):
    client = None
    stage = 'Connexion TLS au serveur source (port 993)'
    def diagnostic(value):
        if isinstance(value, bytes):
            value = value.decode('utf-8', errors='replace')
        text = str(value)
        for key in ('pass1', 'token1', 'refresh_token1'):
            secret = account.get(key)
            if secret:
                text = text.replace(str(secret), '[SECRET MASQUÉ]')
        text = re.sub(r'(?i)Bearer\s+\S+', 'Bearer [SECRET MASQUÉ]', text)
        return ' '.join(text.split())[:1000]

    def failure(detail):
        hint = (' Vérifiez le nom IMAP exact du dossier Envoyés : Sent, INBOX.Sent ou [Gmail]/Sent Mail selon le serveur.'
                if stage.startswith('Ouverture') else '')
        return PreprocessingError(f'Extraction incomplète : {stage} : {diagnostic(detail)}.{hint} Aucun message modifié.')

    def checked(result):
        if result[0] != 'OK':
            details = ' | '.join(diagnostic(row) for row in (result[1] or []) if isinstance(row, (bytes, str)))
            raise failure(f'IMAP {result[0]} | {details or "aucun détail fourni par le serveur"}')
        return result[1]
    async def call(fn, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
    def stopped():
        if active['cancelled']:
            raise PreprocessingError('Extraction arrêtée ; aucune liste importée.')
    addresses, scanned = set(), 0
    advanced = account.get("contact_export", False)
    contacts = {}
    try:
        stopped()
        client = await call(imaplib.IMAP4_SSL, account['host1'], port=993,
                            ssl_context=ssl.create_default_context(), timeout=30)
        stage = 'Authentification source'
        if account.get('authmech1') == 'XOAUTH2':
            auth = ('user=' + account['user1'] + '\x01auth=Bearer ' + account['token1'] + '\x01\x01').encode()
            checked(await call(client.authenticate, 'XOAUTH2', lambda _: auth))
        else:
            checked(await call(client.login, account['user1'], account['pass1']))
        folder = account.get('sent_folder', 'Sent')
        if account.get('sent_auto'):
            stage = 'Détection du dossier Envoyés (LIST)'
            folder = sent_mailbox(checked(await call(client.list, '""', '*')))
        account['resolved_sent_folder'] = folder
        limit = account.get('sent_limit', 500)
        stopped()
        progress(f'Dossier : {folder} | Lecture des {limit} messages les plus récents (ordre UID).')
        stage = f'Ouverture du dossier {folder} en lecture seule (EXAMINE)'
        checked(await call(client.select, quote_mailbox(folder), readonly=True))
        stage = f'Recherche des messages du dossier {folder} (UID SEARCH ALL)'
        rows = checked(await call(client.uid, 'SEARCH', None, 'ALL'))
        uids = b' '.join(row for row in rows if isinstance(row, bytes)).split()
        if not all(uid.isdigit() for uid in uids):
            raise PreprocessingError('Liste des UID IMAP invalide.')
        account['sent_total_messages'] = len(set(uids))
        uids = sorted(set(uids), key=int, reverse=True)[:limit]
        for offset in range(0, len(uids), 100):
            stopped()
            batch = uids[offset:offset + 100]
            if not advanced:
                stage = f'Lecture des en-têtes To du dossier {folder} (UID FETCH, lot {offset // 100 + 1})'
                data = checked(await call(client.uid, 'FETCH', b','.join(batch), '(BODY.PEEK[HEADER.FIELDS (TO)])'))
                for item in data:
                    if isinstance(item, tuple) and isinstance(item[1], bytes):
                        addresses.update(addresses_from_header(item[1]) - whitelist)
            if advanced:
                for uid in batch:
                    stopped()
                    stage = f'Lecture des coordonnées (UID {uid.decode()})'
                    metadata = checked(await call(client.uid, 'FETCH', uid, '(RFC822.SIZE)'))
                    size_row = b' '.join(row for row in metadata if isinstance(row, bytes))
                    size = re.search(rb'RFC822.SIZE (\d+)', size_row)
                    if not size:
                        raise failure('taille du message absente')
                    if int(size[1]) > 262144:
                        stage = f'Lecture des destinataires (UID {uid.decode()})'
                        headers = checked(await call(client.uid, 'FETCH', uid, '(BODY.PEEK[HEADER.FIELDS (TO)])'))
                        for item in headers:
                            if isinstance(item, tuple) and isinstance(item[1], bytes):
                                merge_contacts(contacts, recipients(item[1], whitelist))
                        account['contact_bodies_skipped'] = account.get('contact_bodies_skipped', 0) + 1
                        scanned += 1
                        continue
                    message_rows = checked(await call(client.uid, 'FETCH', uid, '(BODY.PEEK[])'))
                    bodies = [row[1] for row in message_rows if isinstance(row, tuple) and isinstance(row[1], bytes)]
                    if len(bodies) != 1 or len(bodies[0]) > 262144:
                        raise failure('message incomplet ou trop volumineux')
                    raw = bodies[0]
                    wanted = recipients(raw, whitelist)
                    merge_contacts(contacts, wanted)
                    additions = enrich_contacts(raw, set(wanted))
                    merge_contacts(contacts, additions)
                    scanned += 1
                    progress(f'Contacts trouvés : {len(contacts)} | Messages examinés : {scanned}/{len(uids)}')
            else:
                scanned += len(batch)
            if advanced:
                addresses.update(contacts)
            progress(f'Dossier : {folder} | Messages examinés : {scanned}/{len(uids)} | Destinataires uniques : {len(addresses)}')
        stopped()
        return (list(contacts.values()) if advanced else sorted(addresses)), scanned
    except (imaplib.IMAP4.error, OSError) as exc:
        raise failure(f'{type(exc).__name__} | {exc}') from None
    except (ValueError, TypeError, IndexError) as error:
        if 'Trop de contacts' in str(error):
            raise PreprocessingError('Plus de 5 000 contacts trouvés : réduisez le nombre de messages à examiner.') from None
        raise failure('réponse IMAP invalide ou inattendue') from None
    finally:
        if client:
            try:
                await call(client.logout)
            except (imaplib.IMAP4.error, OSError):
                pass


def listed_folder_names(entries):
    folders = set()
    for entry in entries:
        if not entry:
            continue
        raw = entry[0] if isinstance(entry, tuple) else entry
        match = re.fullmatch(rb'\(([^)]*)\) (NIL|"(?:[^"\\]|\\.)*") (.+)', raw)
        if not match:
            raise PreprocessingError('Réponse LIST illisible.')
        if {b'\\NOSELECT', b'\\NONEXISTENT'} & set(match[1].upper().split()):
            continue
        name = entry[1] if isinstance(entry, tuple) else match[3]
        if not isinstance(entry, tuple) and name.startswith(b'"') and name.endswith(b'"'):
            name = re.sub(rb'\\(.)', rb'\1', name[1:-1])
        def decode(group):
            encoded = group[1]
            if not encoded:
                return '&'
            return b64decode(encoded.replace(',', '/') + '=' * (-len(encoded) % 4), validate=True).decode('utf-16-be')
        display = re.sub(r'&([A-Za-z0-9+,]*)-', decode, name.decode('ascii'))
        if display and display == display.strip() and not any(ord(c) < 32 or ord(c) == 127 or c in '\u0085\u2028\u2029' for c in display):
            folders.add(display)
    return sorted(folders, key=lambda name: (name.casefold(), name))


def extract_folders(account):
    client = None
    stage = 'connexion TLS'
    try:
        client = imaplib.IMAP4_SSL(account['host1'], port=993, ssl_context=ssl.create_default_context(), timeout=30)
        stage = 'authentification'
        if account['authmech1'] == 'XOAUTH2':
            auth = ('user=' + account['user1'] + '\x01auth=Bearer ' + account['token1'] + '\x01\x01').encode()
            status, _ = client.authenticate('XOAUTH2', lambda _: auth)
        else:
            status, _ = client.login(account['user1'], account['pass1'])
        if status != 'OK':
            raise PreprocessingError('Authentification IMAP source refusée.')
        stage = 'liste des dossiers'
        status, data = client.list()
        if status != 'OK':
            raise PreprocessingError('Le serveur IMAP a refusé la commande LIST.')
        return listed_folder_names(data)
    except (imaplib.IMAP4.error, OSError, ValueError, TypeError) as error:
        raise PreprocessingError(f'Extraction impossible : {stage}. Vérifiez la connexion source.') from None
    finally:
        if client:
            try:
                client.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
