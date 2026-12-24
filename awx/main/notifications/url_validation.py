import ipaddress
import logging
import socket
from urllib.parse import urlparse

from django.conf import settings
from requests.exceptions import RequestException
from requests.models import PreparedRequest
from requests.utils import get_environ_proxies

logger = logging.getLogger('awx.main.notifications.url_validation')

# Link-local addresses are always blocked regardless of allowlist settings.
# Protects cloud metadata endpoints (169.254.169.254) even if DNS is subverted
# for an allowlisted hostname.
_DENY_NETWORKS = (
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('fe80::/10'),
)


class SSRFBlockedError(Exception):
    pass


def _is_always_denied(ip):
    check_ip = getattr(ip, 'ipv4_mapped', None) or ip
    for net in _DENY_NETWORKS:
        if check_ip in net:
            return True
    return False


def _is_ip_allowed(ip, allow_list):
    for entry in allow_list:
        try:
            if ip in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            pass
    return False


def _is_hostname_allowed(hostname, allow_list):
    hostname = hostname.lower()
    for entry in allow_list:
        try:
            ipaddress.ip_network(entry, strict=False)
            continue
        except ValueError:
            pass
        entry = entry.lower()
        if hostname == entry:
            return True
        # ".example.com" matches "foo.example.com" but not "example.com"
        if entry.startswith('.') and hostname.endswith(entry):
            return True
    return False


def _proxy_active_for_url(url):
    """Return True if an HTTP proxy will handle the request for this URL.

    When a proxy is active, the controller sends the request to the proxy, which
    does its own DNS resolution and connects to the destination.  The controller
    never connects to the destination directly, so resolving the destination
    hostname locally and checking the resulting IP is both incorrect (different
    DNS context) and harmful (blocks legitimate proxy-routed traffic).

    Security implications of skipping validation for proxied requests:

    - SSRF risk shifts to the proxy.  If the proxy can reach internal services,
      a Notification Admin can reach them through the proxy.  Restricting what
      the proxy can connect to is the responsibility of the proxy configuration
      (ACLs, destination allowlists, egress rules), not the controller.

    - The NOTIFICATION_IP_ALLOW_LIST setting has no effect on proxied requests
      to hostnames.  It still applies to IP-literal URLs, which validate_url()
      checks before consulting the proxy configuration.

    - NO_PROXY destinations are still validated, because the controller connects
      to them directly.

    - The SMTP email backend is unaffected.  It uses smtplib (raw TCP), which
      does not honor HTTP proxy environment variables.
    """
    proxies = get_environ_proxies(url)
    if not proxies:
        return False
    scheme = urlparse(url).scheme.lower()
    return scheme in proxies or 'all' in proxies


def _parse_literal_ip(hostname):
    """Return an ip_address if the URL host is an IP literal, else None.

    Besides canonical IPv4/IPv6 text, this accepts the legacy IPv4 forms that
    inet_aton() understands (decimal 2130706433, hex 0x7f000001, octal, short
    forms such as 127.1).  A proxy or resolver may interpret those as IPs, so
    they must not be mistaken for hostnames.
    """
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        pass
    if hostname and all(c in '0123456789abcdefABCDEFxX.' for c in hostname):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(hostname))
        except (OSError, ValueError):
            pass
    return None


def _check_ip(ip, hostname, allow_list, hostname_allowed=False):
    if _is_always_denied(ip):
        raise SSRFBlockedError(f"Notification URL {hostname!r} resolves to link-local address {ip} (always blocked)")
    if not hostname_allowed:
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            if not _is_ip_allowed(ip, allow_list):
                raise SSRFBlockedError(f"Notification URL {hostname!r} resolves to blocked address {ip}")


def _normalize_url(url):
    """Return the URL exactly as `requests` will send it.

    requests percent-decodes and IDNA-normalizes the host (``%31%32%37.0.0.1`` becomes
    ``127.0.0.1``) while urlparse() does not.  Validating anything other than the
    prepared URL lets an encoded literal slip past the IP checks and defeats NO_PROXY
    matching, which requests evaluates against the prepared URL.
    """
    prepared = PreparedRequest()
    try:
        prepared.prepare_url(url, None)
    except (RequestException, ValueError) as e:
        raise SSRFBlockedError(f"Notification URL has no hostname or is invalid: {url}: {e}")
    return prepared.url


def validate_url(url):
    """Resolve the URL's hostname and reject private, loopback, and link-local addresses
    unless the resolved IP or hostname is in NOTIFICATION_IP_ALLOW_LIST.
    Link-local addresses (169.254.0.0/16, fe80::/10) are always blocked.

    IP-literal hosts are always validated, with or without a proxy: no DNS is
    involved, so the address the proxy would connect to is the one in the URL.
    For hostnames, validation is skipped when an HTTP proxy is configured for
    this URL, because the controller does not connect to the destination
    directly and cannot know what the proxy will resolve."""
    original_url = url
    url = _normalize_url(url)
    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname:
        raise SSRFBlockedError(f"Notification URL has no hostname: {original_url}")

    allow_list = getattr(settings, 'NOTIFICATION_IP_ALLOW_LIST', [])

    literal_ip = _parse_literal_ip(hostname)
    if literal_ip is not None:
        _check_ip(literal_ip, hostname, allow_list)
        return original_url

    if _proxy_active_for_url(url):
        logger.info("Proxy active for notification URL %r, skipping SSRF destination check", hostname)
        return original_url

    hostname_allowed = _is_hostname_allowed(hostname, allow_list)

    try:
        addrinfo = socket.getaddrinfo(hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        if hostname_allowed:
            return original_url
        raise SSRFBlockedError(f"Cannot resolve notification URL hostname {hostname!r}: {e}")

    for family, _, _, _, sockaddr in addrinfo:
        _check_ip(ipaddress.ip_address(sockaddr[0]), hostname, allow_list, hostname_allowed)

    return original_url


def get_hostname(url):
    return urlparse(url).hostname
