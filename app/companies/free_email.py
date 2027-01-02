"""Free email services (Gmail, Yahoo…). A company is expected to use its own address;
an agency admin can allow a free one after checking the documents (user decision 2027-01-02)."""

# The name before the first dot: gmail.com, yahoo.co.uk and yahoo.co.ke all match "yahoo" etc.
_FREE_NAMES = {
    "gmail", "googlemail", "yahoo", "ymail", "rocketmail", "outlook", "hotmail", "live", "msn", "icloud",
    "aol", "proton", "protonmail", "zoho", "zohomail", "yandex", "tutanota", "tuta", "fastmail", "hey",
}
_FREE_DOMAINS = {
    "me.com", "mac.com", "pm.me", "mail.com", "email.com", "gmx.com", "gmx.net", "gmx.de", "mail.ru", "inbox.com",
    "qq.com", "163.com", "duck.com",
}
# An own domain may share a service's name; only the services' usual endings count as free.
_FREE_ENDINGS = {
    "com", "net", "me", "co.uk", "co.ke", "co.za", "co.in", "co.jp", "fr", "de", "es", "it", "ca", "in", "ru", "io",
    "com.au", "com.br", "co",
}


def is_free_email(email: str | None) -> bool:
    if not email or "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1].strip().lower()
    if domain in _FREE_DOMAINS:
        return True
    name, _, ending = domain.partition(".")
    return name in _FREE_NAMES and ending in _FREE_ENDINGS
