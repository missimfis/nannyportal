from celery import shared_task
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from geopy.exc import GeocoderServiceError, GeocoderTimedOut


@shared_task(
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
)
def deliver_email(subject, body, from_email, recipient_list, html_message=None):
    message = EmailMultiAlternatives(
        subject,
        body,
        from_email,
        recipient_list,
    )
    if html_message:
        message.attach_alternative(html_message, "text/html")
    return message.send(fail_silently=False)


@shared_task(
    autoretry_for=(GeocoderServiceError, GeocoderTimedOut),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=2,
)
def geocode_search_term(query):
    from .utils import (
        SEARCH_GEOCODE_CACHE_SECONDS,
        _get_geolocator,
        _search_geocode_cache_key,
    )

    cache_key = _search_geocode_cache_key(query)
    try:
        location = _get_geolocator().geocode(query, timeout=3)
        if location is None:
            cache.set(cache_key, (0.0, 0.0), timeout=10 * 60)
        else:
            cache.set(
                cache_key,
                (float(location.latitude), float(location.longitude)),
                timeout=SEARCH_GEOCODE_CACHE_SECONDS,
            )
    finally:
        cache.delete(f'{cache_key}:pending')
