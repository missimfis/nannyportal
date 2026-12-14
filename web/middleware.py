import ipaddress
import logging
import time

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse

logger = logging.getLogger(__name__)


def _parse_rate(value, default_limit, default_window):
    try:
        limit_s, window_s = str(value).split('/', 1)
        return max(1, int(limit_s)), max(1, int(window_s))
    except (TypeError, ValueError):
        return default_limit, default_window


class SimpleRateLimitMiddleware:
    """Cache-backed request throttling for abuse-prone endpoints.

    Production settings require a shared Redis cache. Keep edge/WAF rate
    limiting enabled as an additional protection layer.
    """

    RULES = {
        ('POST', 'login'): ('RATE_LIMIT_LOGIN', 10, 300),
        ('POST', 'password_reset'): ('RATE_LIMIT_PASSWORD_RESET', 5, 900),
        ('POST', 'web:create-user'): ('RATE_LIMIT_SIGNUP', 10, 3600),
        ('POST', 'web:contact'): ('RATE_LIMIT_CONTACT', 10, 3600),
        ('POST', 'web:nachrichten'): ('RATE_LIMIT_MESSAGE', 60, 300),
        ('POST', 'web:schnuppern'): ('RATE_LIMIT_SEARCH', 30, 300),
        ('POST', 'web:startseitenanny'): ('RATE_LIMIT_SEARCH', 30, 300),
        ('POST', 'web:startseiteeltern'): ('RATE_LIMIT_SEARCH', 30, 300),
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in ('POST',):
            match = getattr(request, 'resolver_match', None)
            if match is None:
                try:
                    match = request.resolver_match
                except Exception:
                    match = None
            # Resolve lazily if not yet resolved
            view_name = None
            try:
                from django.urls import resolve
                match = match or resolve(request.path_info)
                view_name = match.view_name
            except Exception:
                view_name = None

            rule = self.RULES.get((request.method, view_name))
            if rule:
                setting_name, dlim, dwin = rule
                limit, window = _parse_rate(getattr(settings, setting_name, None), dlim, dwin)
                ident = self._client_ip(request)
                key = f"rl:{view_name}:{ident}:{int(time.time() // window)}"
                try:
                    if cache.add(key, 1, timeout=window):
                        count = 1
                    else:
                        count = cache.incr(key)
                except Exception:
                    logger.exception("Rate-limit cache failed for %s", view_name)
                    response = HttpResponse(
                        'Request throttling is temporarily unavailable.',
                        status=503,
                    )
                    response['Retry-After'] = str(window)
                    return response
                if count > limit:
                    resp = HttpResponse('Too many requests. Please try again later.', status=429)
                    resp['Retry-After'] = str(window)
                    return resp

        return self.get_response(request)

    @staticmethod
    def _client_ip(request):
        remote_addr = request.META.get('REMOTE_ADDR', 'unknown')
        try:
            remote_ip = ipaddress.ip_address(remote_addr)
            trusted_networks = [
                ipaddress.ip_network(cidr, strict=False)
                for cidr in settings.RATE_LIMIT_TRUSTED_PROXY_CIDRS
            ]
        except ValueError:
            logger.error("Invalid client or trusted proxy IP configuration")
            return remote_addr

        if not any(remote_ip in network for network in trusted_networks):
            return remote_ip.compressed

        forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
        if not forwarded_for:
            return remote_ip.compressed

        try:
            forwarded_ips = [
                ipaddress.ip_address(value.strip())
                for value in forwarded_for.split(',')
            ]
        except ValueError:
            logger.warning("Ignoring malformed X-Forwarded-For header")
            return remote_ip.compressed

        for address in reversed([*forwarded_ips, remote_ip]):
            if not any(address in network for network in trusted_networks):
                return address.compressed
        return remote_ip.compressed
