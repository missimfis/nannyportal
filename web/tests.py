import os
import struct
import subprocess
import sys
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
import zlib

import stripe
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from web.image_utils import process_profile_image
from web.forms import ContactForm
from web.middleware import SimpleRateLimitMiddleware
from web.models import (
    Angabejob,
    Description,
    Nachrichten,
    Price,
    Profil,
    Profilbild,
    Subscription,
    UserSubscription,
)
from web.tasks import geocode_search_term
from web.utils import (
    _filter_users_by_distance,
    _resolve_search_origin,
    _search_geocode_cache_key,
    geocode_address,
    get_point,
    get_populated_nannys,
    send_contact_email,
)


class ProductionConfigurationTests(SimpleTestCase):
    def test_missing_secret_fails_even_when_bytecode_is_disabled(self):
        repository_root = os.path.dirname(os.path.dirname(__file__))
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": repository_root,
            "SECRET_KEY": "",
            "DEBUG": "False",
            "DJANGO_ALLOW_INSECURE_DEFAULTS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        result = subprocess.run(
            [sys.executable, "-c", "import mysite.settings"],
            cwd=repository_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SECRET_KEY must be set", result.stderr)


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    STRIPE_SECRET_KEY="sk_test_secret",
    STRIPE_WEBHOOK_SECRET="whsec_test",
)
class PaymentSecurityTests(TestCase):
    def setUp(self):
        self.subscription = Subscription.objects.create(
            name="Abonnement",
            stripe_product_id="prod_test",
        )
        self.price = Price.objects.create(
            subscription=self.subscription,
            stripe_price_id="price_test",
            price=1900,
        )
        self.user = User.objects.create_user(
            username="paid@example.com",
            email="paid@example.com",
            password="Sup3rS3cret!42",
        )
        self.client.force_login(self.user)

    def checkout_url(self):
        return reverse("web:create-checkout-session", args=[self.price.pk])

    def webhook_event(self, **overrides):
        event = {
            "id": "evt_test",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test",
                    "mode": "payment",
                    "payment_status": "paid",
                    "amount_total": self.price.price,
                    "client_reference_id": None,
                    "metadata": {},
                }
            },
        }
        session = event["data"]["object"]
        session.update(overrides)
        return event

    def post_webhook(self, event, signature="sig_test"):
        import json

        payload = json.dumps(event).encode()
        return self.client.post(
            reverse("web:stripe-webhook"),
            data=payload,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=signature,
        )

    def test_checkout_requires_post(self):
        response = self.client.get(self.checkout_url())
        self.assertEqual(response.status_code, 405)
        self.assertEqual(UserSubscription.objects.count(), 0)

    def test_checkout_requires_authentication(self):
        response = Client().post(self.checkout_url())
        self.assertRedirects(
            response,
            f"{settings.LOGIN_URL}?next={self.checkout_url()}",
            fetch_redirect_response=False,
        )
        self.assertEqual(UserSubscription.objects.count(), 0)

    @patch("web.views.views_subscription.stripe.checkout.Session.create")
    def test_checkout_creates_pending_subscription_only(self, create_session):
        create_session.return_value = SimpleNamespace(
            id="cs_test",
            url="https://checkout.stripe.com/c/pay/cs_test",
        )

        response = self.client.post(self.checkout_url())

        self.assertRedirects(
            response,
            "https://checkout.stripe.com/c/pay/cs_test",
            fetch_redirect_response=False,
        )
        subscription = UserSubscription.objects.get()
        self.assertEqual(subscription.user, self.user)
        self.assertEqual(subscription.price, self.price)
        self.assertFalse(subscription.activated)
        self.assertEqual(subscription.stripe_checkout_session_id, "cs_test")

        kwargs = create_session.call_args.kwargs
        self.assertEqual(kwargs["client_reference_id"], str(subscription.pk))
        self.assertEqual(
            kwargs["metadata"]["user_subscription_id"],
            str(subscription.pk),
        )
        self.assertEqual(kwargs["line_items"][0]["price"], "price_test")
        self.assertEqual(kwargs["success_url"], "http://testserver/success")
        self.assertEqual(kwargs["cancel_url"], "http://testserver/cancel")

    def test_success_page_does_not_activate_subscription(self):
        subscription = UserSubscription.objects.create(
            user=self.user,
            price=self.price,
            activated=False,
        )

        response = self.client.get(reverse("web:success"))

        self.assertEqual(response.status_code, 200)
        subscription.refresh_from_db()
        self.assertFalse(subscription.activated)

    def test_webhook_rejects_invalid_signature(self):
        error = stripe.SignatureVerificationError("bad signature", "sig_test")
        with patch(
            "web.views.views_subscription.stripe.Webhook.construct_event",
            side_effect=error,
        ):
            response = self.post_webhook(self.webhook_event())

        self.assertEqual(response.status_code, 400)
        self.assertEqual(UserSubscription.objects.count(), 0)

    def test_webhook_requires_secret_configuration(self):
        with override_settings(STRIPE_WEBHOOK_SECRET=None):
            response = self.post_webhook(self.webhook_event())

        self.assertEqual(response.status_code, 500)
        self.assertEqual(UserSubscription.objects.count(), 0)

    @patch("web.views.views_subscription.stripe.Webhook.construct_event")
    def test_webhook_ignores_unpaid_session(self, construct_event):
        construct_event.return_value = self.webhook_event(
            payment_status="unpaid",
        )
        subscription = UserSubscription.objects.create(
            user=self.user,
            price=self.price,
        )

        response = self.post_webhook(construct_event.return_value)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            construct_event.call_args.args[2],
            "whsec_test",
        )
        subscription.refresh_from_db()
        self.assertFalse(subscription.activated)

    @patch("web.views.views_subscription.stripe.Webhook.construct_event")
    def test_webhook_activates_only_after_verified_payment(self, construct_event):
        event = self.webhook_event(
            client_reference_id=None,
            metadata={"user_subscription_id": "placeholder"},
        )
        construct_event.return_value = event
        old_valid_from = timezone.now() - timedelta(days=10)
        subscription = UserSubscription.objects.create(
            user=self.user,
            price=self.price,
            activated=False,
            valid_from=old_valid_from,
        )
        event["data"]["object"]["client_reference_id"] = str(subscription.pk)
        event["data"]["object"]["metadata"]["user_subscription_id"] = str(
            subscription.pk
        )

        response = self.post_webhook(event)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            construct_event.call_args.args[2],
            "whsec_test",
        )
        subscription.refresh_from_db()
        self.assertTrue(subscription.activated)
        self.assertGreater(subscription.valid_from, old_valid_from)
        self.assertEqual(subscription.stripe_checkout_session_id, "cs_test")

    @patch("web.views.views_subscription.stripe.Webhook.construct_event")
    def test_webhook_rejects_amount_mismatch(self, construct_event):
        event = self.webhook_event(amount_total=self.price.price + 1)
        construct_event.return_value = event
        subscription = UserSubscription.objects.create(
            user=self.user,
            price=self.price,
        )
        event["data"]["object"]["metadata"]["user_subscription_id"] = str(
            subscription.pk
        )

        response = self.post_webhook(event)

        self.assertEqual(response.status_code, 400)
        subscription.refresh_from_db()
        self.assertFalse(subscription.activated)

    @patch("web.views.views_subscription.stripe.Webhook.construct_event")
    def test_webhook_rejects_session_mismatch(self, construct_event):
        event = self.webhook_event(id="cs_test")
        construct_event.return_value = event
        subscription = UserSubscription.objects.create(
            user=self.user,
            price=self.price,
            stripe_checkout_session_id="cs_another",
        )
        event["data"]["object"]["metadata"]["user_subscription_id"] = str(
            subscription.pk
        )

        response = self.post_webhook(event)

        self.assertEqual(response.status_code, 400)
        subscription.refresh_from_db()
        self.assertFalse(subscription.activated)

    @patch("web.views.views_subscription.stripe.Webhook.construct_event")
    def test_webhook_rejects_invalid_subscription_reference(self, construct_event):
        construct_event.return_value = self.webhook_event(metadata={
            "user_subscription_id": "not-an-id",
        })

        response = self.post_webhook(construct_event.return_value)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(UserSubscription.objects.count(), 0)


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class SignupTests(TestCase):
    def setUp(self):
        self.nanny_group = Group.objects.create(name="Nanny")
        self.parent_group = Group.objects.create(name="Eltern")
        self.admin_group = Group.objects.create(name="Admins")

    def registration_data(self, email="signup@example.com"):
        return {
            "first_name": "Test",
            "last_name": "Person",
            "username": email,
            "password1": "Sup3rS3cret!42",
            "password2": "Sup3rS3cret!42",
        }

    def test_non_public_group_is_rejected_and_not_created(self):
        other_group = Group.objects.create(name="Other")
        response = self.client.post(
            reverse("web:create-user", args=[other_group.pk]),
            self.registration_data("other@example.com"),
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(User.objects.filter(username="other@example.com").exists())
        self.assertEqual(Group.objects.filter(name="Other").count(), 1)

    def test_admin_group_is_rejected(self):
        response = self.client.post(
            reverse("web:create-user", args=[self.admin_group.pk]),
            self.registration_data("admin@example.com"),
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(User.objects.filter(username="admin@example.com").exists())

    def test_public_group_signup_is_allowed(self):
        response = self.client.post(
            reverse("web:create-user", args=[self.nanny_group.pk]),
            self.registration_data(),
        )

        self.assertRedirects(
            response,
            reverse("web:create-profil"),
            fetch_redirect_response=False,
        )
        user = User.objects.get(username="signup@example.com")
        self.assertEqual(list(user.groups.all()), [self.nanny_group])
        self.assertIn("_auth_user_id", self.client.session)


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class AccountTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="delete@example.com",
            password="Sup3rS3cret!42",
        )
        self.client.force_login(self.user)

    def test_delete_user_requires_post(self):
        response = self.client.get(reverse("web:delete-user"))

        self.assertEqual(response.status_code, 405)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_delete_user_requires_authentication(self):
        response = Client().post(reverse("web:delete-user"))

        self.assertEqual(response.status_code, 302)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_post_deletes_account_and_logs_out(self):
        response = self.client.post(reverse("web:delete-user"))

        self.assertRedirects(
            response,
            reverse("web:index"),
            fetch_redirect_response=False,
        )
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_logout_view_logs_user_out(self):
        self.assertIn("_auth_user_id", self.client.session)

        response = self.client.get(reverse("web:logout_view"))
        self.assertEqual(response.status_code, 405)
        self.assertIn("_auth_user_id", self.client.session)

        self.client.post(reverse("web:logout_view"))

        self.assertNotIn("_auth_user_id", self.client.session)


class RateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    @override_settings(RATE_LIMIT_LOGIN="1/300", RATE_LIMIT_TRUSTED_PROXY_CIDRS=[])
    def test_limit_uses_cache_counter(self):
        middleware = SimpleRateLimitMiddleware(lambda request: HttpResponse())
        first = self.factory.post(
            "/accounts/login/",
            REMOTE_ADDR="198.51.100.10",
            HTTP_X_FORWARDED_FOR="203.0.113.99",
        )
        second = self.factory.post(
            "/accounts/login/",
            REMOTE_ADDR="198.51.100.10",
            HTTP_X_FORWARDED_FOR="203.0.113.99",
        )

        self.assertEqual(middleware(first).status_code, 200)
        self.assertEqual(middleware(second).status_code, 429)

    @override_settings(RATE_LIMIT_LOGIN="1/300", RATE_LIMIT_TRUSTED_PROXY_CIDRS=[])
    @patch("web.middleware.cache.add", side_effect=RuntimeError("cache unavailable"))
    def test_cache_failure_rejects_limited_request(self, _cache_add):
        middleware = SimpleRateLimitMiddleware(lambda request: HttpResponse())
        request = self.factory.post(
            "/accounts/login/",
            REMOTE_ADDR="198.51.100.11",
        )

        with self.assertLogs("web.middleware", level="ERROR"):
            response = middleware(request)
        self.assertEqual(response.status_code, 503)

    @override_settings(RATE_LIMIT_TRUSTED_PROXY_CIDRS=[])
    def test_forwarded_ip_is_ignored_without_trusted_proxy(self):
        request = self.factory.get(
            "/",
            REMOTE_ADDR="198.51.100.12",
            HTTP_X_FORWARDED_FOR="203.0.113.1",
        )

        self.assertEqual(
            SimpleRateLimitMiddleware._client_ip(request),
            "198.51.100.12",
        )

    @override_settings(RATE_LIMIT_TRUSTED_PROXY_CIDRS=["10.0.0.0/8"])
    def test_forwarded_ip_is_resolved_through_trusted_proxy_chain(self):
        request = self.factory.get(
            "/",
            REMOTE_ADDR="10.0.0.1",
            HTTP_X_FORWARDED_FOR="198.51.100.12, 10.0.0.2",
        )

        self.assertEqual(
            SimpleRateLimitMiddleware._client_ip(request),
            "198.51.100.12",
        )


class ContactFormTests(SimpleTestCase):
    def test_message_length_is_bounded(self):
        form = ContactForm(data={
            "email": "sender@example.com",
            "message": "a" * 5001,
        })

        self.assertFalse(form.is_valid())
        self.assertIn("message", form.errors)


class ImageUploadValidationTests(TestCase):
    def test_rejects_image_above_pixel_limit(self):
        ihdr = struct.pack(">IIBBBBB", 5001, 5000, 8, 2, 0, 0, 0)
        chunk = b"IHDR" + ihdr
        image_bytes = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", len(ihdr))
            + chunk
            + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
        )
        idat = zlib.compress(b"\x00")
        image_bytes += (
            struct.pack(">I", len(idat))
            + b"IDAT"
            + idat
            + struct.pack(">I", zlib.crc32(b"IDAT" + idat) & 0xFFFFFFFF)
        )
        uploaded_file = SimpleUploadedFile(
            "large.png",
            image_bytes,
            content_type="image/png",
        )

        with self.assertRaises(ValidationError) as error:
            process_profile_image(uploaded_file)
        self.assertIn("Bildauflösung ist zu groß.", error.exception.messages)


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class InboxTests(TestCase):
    def setUp(self):
        self.group = Group.objects.create(name="Eltern")
        self.user = User.objects.create_user(
            username="inbox@example.com",
            password="Sup3rS3cret!42",
        )
        self.user.groups.add(self.group)
        self.other = User.objects.create_user(
            username="other@example.com",
            password="Sup3rS3cret!42",
        )
        self.client.force_login(self.user)

    def conversation_url(self):
        return reverse("web:nachrichten", args=[self.other.pk])

    @patch("web.views.views_general.send_new_message_email")
    def test_conversation_deletion_requires_post(self, _send_email):
        Nachrichten.objects.create(
            sender=self.other,
            empfaenger=self.user,
            meldung="Hallo",
        )

        response = self.client.get(self.conversation_url() + "?delete=True")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Nachrichten.objects.count(), 1)

        response = self.client.post(self.conversation_url(), {"delete": "True"})
        self.assertRedirects(
            response,
            reverse("web:nachrichten"),
            fetch_redirect_response=False,
        )
        self.assertEqual(Nachrichten.objects.count(), 0)

    def test_conversation_messages_are_paginated(self):
        for number in range(60):
            Nachrichten.objects.create(
                sender=self.other,
                empfaenger=self.user,
                meldung=f"Nachricht {number}",
            )

        response = self.client.get(self.conversation_url())

        self.assertEqual(response.status_code, 200)
        page = response.context["meldungen"]
        self.assertEqual(len(page), 50)
        self.assertEqual(page.paginator.num_pages, 2)


class SearchPerformanceTests(TestCase):
    def setUp(self):
        geocode_address.cache_clear()

    def tearDown(self):
        geocode_address.cache_clear()

    def create_nanny(self, username, lat=47.3769, lon=8.5417):
        nanny_group, _ = Group.objects.get_or_create(name="Nanny")
        user = User.objects.create_user(username=username, password="pw")
        user.groups.add(nanny_group)
        Profil.objects.create(
            user=user,
            plz=8000,
            ort="Zürich",
            birth_date=timezone.now(),
            salary=20,
            lat=lat,
            lon=lon,
        )
        return user

    @patch("web.utils.geolocator.geocode")
    def test_geocoding_results_are_cached(self, geocode):
        geocode.return_value = SimpleNamespace(
            latitude=47.3769,
            longitude=8.5417,
        )

        self.assertEqual(get_point("Zürich"), (47.3769, 8.5417))
        self.assertEqual(get_point("zürich"), (47.3769, 8.5417))

        geocode.assert_called_once_with("zürich", timeout=2)

    @override_settings(CELERY_BROKER_URL="")
    @patch("web.utils.get_point")
    def test_search_does_not_geocode_synchronously(self, get_point):
        self.assertEqual(_resolve_search_origin("Zürich"), (0.0, 0.0))
        get_point.assert_not_called()

    @override_settings(CELERY_BROKER_URL="redis://localhost:6379/0")
    @patch("web.tasks.geocode_search_term.delay")
    def test_search_queues_geocode_once_on_cache_miss(self, enqueue):
        cache_key = _search_geocode_cache_key("zürich")
        cache.delete(cache_key)
        cache.delete(f"{cache_key}:pending")

        self.assertEqual(_resolve_search_origin("Zürich"), (0.0, 0.0))
        self.assertEqual(_resolve_search_origin("Zürich"), (0.0, 0.0))

        enqueue.assert_called_once_with("zürich")

    @patch("web.utils._get_geolocator")
    def test_geocode_task_caches_result_and_clears_pending_lock(self, get_geolocator):
        query = "lausanne"
        cache_key = _search_geocode_cache_key(query)
        cache.set(f"{cache_key}:pending", True, timeout=60)
        get_geolocator.return_value.geocode.return_value = SimpleNamespace(
            latitude=46.5197,
            longitude=6.6323,
        )

        geocode_search_term.run(query)

        self.assertEqual(cache.get(cache_key), (46.5197, 6.6323))
        self.assertIsNone(cache.get(f"{cache_key}:pending"))

    @override_settings(
        CELERY_BROKER_URL="redis://localhost:6379/0",
        EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
        DEFAULT_FROM_EMAIL="info@example.com",
    )
    @patch("web.tasks.deliver_email.delay")
    def test_contact_email_is_queued(self, enqueue):
        with patch("web.utils.E_MAIL_ADDR", "info@example.com"):
            send_contact_email("sender@example.com", "A message")

        enqueue.assert_called_once_with(
            "Kontaktformular Anfrage nanny25.ch",
            "sender@example.com: A message",
            "info@example.com",
            ["info@example.com"],
            None,
        )

    @patch("web.utils.get_point", return_value=(47.3769, 8.5417))
    def test_distance_search_narrows_candidates(self, _get_point):
        near = self.create_nanny("near@example.com")
        self.create_nanny("far@example.com", lat=48.2, lon=11.5)
        nannys = User.objects.filter(groups__name="Nanny")

        result = _filter_users_by_distance(
            nannys,
            Profil,
            "Nanny",
            "Zürich",
            10,
        )

        with self.assertNumQueries(1):
            self.assertEqual(list(result), [near])

    def test_populated_nannys_use_batched_queries(self):
        for number in range(3):
            user = self.create_nanny(f"nanny{number}@example.com")
            Profilbild.objects.create(user=user)
            Description.objects.create(user=user)
            Angabejob.objects.create(
                user=user,
                angabe_job_nanny=True,
                angabe_job_tagesmutter=False,
            )
        nannys = User.objects.filter(groups__name="Nanny").order_by("-last_login")

        with self.assertNumQueries(5):
            populated = get_populated_nannys(nannys)

        self.assertEqual(len(populated), 3)
