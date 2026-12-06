from urllib.parse import unquote_plus, urlsplit, urlunsplit


def normalize_venue_name(value: str) -> str:
    name = " ".join(value.split())
    if not 1 <= len(name) <= 120 or not name.isprintable() or name.lower().startswith(("https://", "http://")):
        raise ValueError("Нужно название площадки длиной от 1 до 120 символов.")
    return name


def place_name_from_maps_url(url: str) -> str | None:
    url = normalize_maps_url(url)
    parts = urlsplit(url)
    if parts.hostname not in {"google.com", "www.google.com", "maps.google.com"}:
        return None
    path = parts.path
    if not path.startswith("/maps/place/"):
        return None
    try:
        value = unquote_plus(path[len("/maps/place/"):].split("/", 1)[0], errors="strict")
    except UnicodeDecodeError:
        return None
    if value.startswith("@"):
        return None
    try:
        return normalize_venue_name(value)
    except ValueError:
        return None


def normalize_maps_url(value: str) -> str:
    value = value.strip()
    if len(value) > 2048 or any(character.isspace() or ord(character) < 32 for character in value):
        raise ValueError("Нужна одна ссылка на Google Maps длиной до 2048 символов.")
    try:
        parts = urlsplit(value)
        if parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443):
            raise ValueError
        host = parts.hostname
        path = parts.path
        if host == "maps.app.goo.gl":
            valid = bool(path and path != "/")
        elif host == "goo.gl":
            valid = path.startswith("/maps/") and len(path) > len("/maps/")
        elif host == "maps.google.com":
            valid = bool(path or parts.query)
        elif host in {"google.com", "www.google.com"}:
            valid = path.startswith("/maps/") or path == "/maps"
        else:
            valid = False
        if not valid:
            raise ValueError
    except ValueError:
        raise ValueError("Пришли ссылку Google Maps: google.com/maps или maps.app.goo.gl.") from None
    # Keep opaque Maps parameters and fragments: they may identify the destination.
    return urlunsplit(("https", host, path, parts.query, parts.fragment))
