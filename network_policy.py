"""Public-web channel policy; Squid enforces resolved destination IPs at runtime."""
import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

_LOCAL_SUFFIXES = ('localhost', 'local', 'lan', 'internal', 'home', 'home.arpa', 'onion')
_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')
# Keep the literal policy consistent across Python versions and with the
# stricter special-purpose ranges already denied by the egress proxy.
_DENIED_IPV4 = tuple(map(ipaddress.ip_network, ('192.0.0.0/24', '192.88.99.0/24')))
_DENIED_IPV6 = tuple(map(ipaddress.ip_network, ('2001::/23', '2002::/16', '3fff::/20')))
_GLOBAL_IPV6_UNICAST = ipaddress.ip_network('2000::/3')


def allowed_host(host: str) -> bool:
    """Accept public IP literals or valid public DNS names, never private literals.

    Hostname resolution is intentionally performed by the isolated egress proxy,
    which denies private/reserved destinations (also for CDN redirects).
    """
    return _approved_host(host) is not None


def _approved_host(host: str) -> str | None:
    """Return the validated ASCII hostname (or IP literal) for policy checks."""
    host = host.lower()
    if not host or '%' in host:
        return None
    try:
        ip = ipaddress.ip_address(host.removesuffix('.'))
    except ValueError:
        pass
    else:
        if isinstance(ip, ipaddress.IPv6Address):
            if ip not in _GLOBAL_IPV6_UNICAST or any(ip in network for network in _DENIED_IPV6):
                return None
        elif any(ip in network for network in _DENIED_IPV4):
            return None
        if ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_link_local or ip.is_loopback):
            return str(ip)
        return None
    try:
        host = host.encode('idna').decode('ascii').removesuffix('.')
    except UnicodeError:
        return None
    if len(host) > 253 or '.' not in host or any(host == s or host.endswith('.' + s) for s in _LOCAL_SUFFIXES):
        return None
    labels = host.split('.')
    # Reject legacy numeric IPv4 forms such as 127.1 or 0x7f.0.0.1.
    if labels[-1].isdigit() or re.fullmatch(r'0x[0-9a-f]+', labels[-1]):
        return None
    return host if all(_LABEL.fullmatch(label) for label in labels) else None


def approved_url(url: str) -> str:
    """Validate a public HTTP(S) URL; retain TikTok's live-only normalization."""
    if not url or any(ord(c) <= 32 or ord(c) == 127 or c == '\\' for c in url):
        raise ValueError('Enter a valid public HTTP or HTTPS URL')
    p = urlsplit(url)
    host = _approved_host(p.hostname or '')
    if p.scheme not in ('http', 'https') or p.username is not None or p.password is not None or host is None:
        raise ValueError('Only public HTTP or HTTPS destinations are allowed')
    # urlsplit also accepts bracketed IPvFuture names and may ignore text
    # around a bracketed literal. Only an ordinary IPv6 authority is allowed.
    if ('[' in p.netloc or ']' in p.netloc) and (
        ':' not in host or not re.fullmatch(r'\[[^\[\]]+\](?::[0-9]+)?', p.netloc)
    ):
        raise ValueError('Enter a valid public HTTP or HTTPS URL')
    if p.port not in (None, 443 if p.scheme == 'https' else 80):
        raise ValueError('Nonstandard destination ports are not allowed')
    if host == 'tiktok.com' or host.endswith('.tiktok.com'):
        match = re.fullmatch(r'/@([A-Za-z0-9_.]+)/?(?:live/?)?', p.path)
        if not match or match.group(1) in ('.', '..'):
            raise ValueError('Enter a TikTok profile or /@username/live URL, not a posted video')
        return urlunsplit(('https', 'www.tiktok.com', '/@' + match.group(1) + '/live', '', ''))
    return url
