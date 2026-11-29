import smtplib
from urllib.parse import urlparse, unquote


def send_email(smtp_url, sender, recipients, subject, body):
    url = urlparse(smtp_url)
    if not url.hostname or not recipients:
        return False

    username = unquote(url.username) if url.username else None
    password = unquote(url.password) if url.password else None
    port = url.port or (465 if url.scheme.lower() == "smtps" else 587)

    if url.scheme.lower() == "smtps":
        server = smtplib.SMTP_SSL(url.hostname, port, timeout=10)
    else:
        server = smtplib.SMTP(url.hostname, port, timeout=10)

    with server as smtp:
        if url.scheme.lower() != "smtps":
            smtp.starttls()
        if username:
            smtp.login(username, password or "")
        message = f"Subject: {subject}\nFrom: {sender}\nTo: {', '.join(recipients)}\n\n{body}\n"
        smtp.sendmail(sender, recipients, message.encode("utf-8"))
    return True
