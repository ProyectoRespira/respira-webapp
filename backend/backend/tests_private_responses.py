"""Unit tests for backend.private_responses (#355).

Served from a URLconf of their own (this module's ``urlpatterns``) so each way
of marking a response private is tested in isolation from the real API; the
real endpoints are covered in ``api.tests_private_hardening``.
"""

from django.http import HttpResponse
from django.test import SimpleTestCase, override_settings
from django.urls import path
from django.views import View
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from .private_responses import (
    PRIVATE_CACHE_CONTROL,
    PrivateResponseMixin,
    path_is_private,
    private_response,
)


def cached_view(request):
    response = HttpResponse("ok")
    response["Cache-Control"] = "public, max-age=600"
    response["Expires"] = "Thu, 01 Jan 2099 00:00:00 GMT"
    response["Vary"] = "Accept-Language"
    return response


@private_response
def decorated_view(request):
    return HttpResponse("ok")


class MixinAPIView(PrivateResponseMixin, APIView):
    authentication_classes: list = []
    permission_classes: list = []

    def get(self, request):
        return Response({"ok": True})


class FailingMixinAPIView(PrivateResponseMixin, APIView):
    authentication_classes: list = []
    permission_classes: list = []

    def get(self, request):
        raise NotFound()


class MixinDjangoView(PrivateResponseMixin, View):
    def get(self, request):
        return HttpResponse("ok")


urlpatterns = [
    path("api/private/cached/", cached_view),
    path("api/public/cached/", cached_view),
    path("api/public/decorated/", decorated_view),
    path("api/public/mixin-drf/", MixinAPIView.as_view()),
    path("api/public/mixin-drf-error/", FailingMixinAPIView.as_view()),
    path("api/public/mixin-django/", MixinDjangoView.as_view()),
]


def vary_of(response) -> set[str]:
    return {
        value.strip().lower()
        for value in response.get("Vary", "").split(",")
        if value.strip()
    }


@override_settings(
    ROOT_URLCONF=__name__, PRIVATE_RESPONSE_PATH_PREFIXES=["/api/private/"]
)
class PrivateResponseMiddlewareTests(SimpleTestCase):
    def assertPrivate(self, response):
        self.assertEqual(response["Cache-Control"], PRIVATE_CACHE_CONTROL)
        self.assertLessEqual({"cookie", "authorization"}, vary_of(response))

    def test_prefix_replaces_whatever_caching_the_view_set(self):
        response = self.client.get("/api/private/cached/")

        self.assertPrivate(response)
        # Replaced, not merged: a `max-age` next to `no-store` is a mixed
        # message some caches resolve the wrong way.
        self.assertNotIn("max-age", response["Cache-Control"])
        self.assertNotIn("public", response["Cache-Control"])
        self.assertNotIn("Expires", response)
        # The view's own Vary is kept.
        self.assertIn("accept-language", vary_of(response))

    def test_public_path_keeps_its_caching(self):
        response = self.client.get("/api/public/cached/")

        self.assertEqual(response["Cache-Control"], "public, max-age=600")
        self.assertIn("Expires", response)
        self.assertIn("accept-language", vary_of(response))
        self.assertNotIn("authorization", vary_of(response))

    def test_unrouted_path_under_the_prefix_is_private(self):
        """A 404 no view produced: only the path can mark it."""
        response = self.client.get("/api/private/does-not-exist/")

        self.assertEqual(response.status_code, 404)
        self.assertPrivate(response)

    def test_decorated_function_view_is_private_outside_the_prefixes(self):
        self.assertPrivate(self.client.get("/api/public/decorated/"))

    def test_mixin_marks_a_drf_view(self):
        self.assertPrivate(self.client.get("/api/public/mixin-drf/"))

    def test_mixin_marks_a_drf_views_error_responses(self):
        response = self.client.get("/api/public/mixin-drf-error/")

        self.assertEqual(response.status_code, 404)
        self.assertPrivate(response)

    def test_mixin_marks_a_django_view(self):
        self.assertPrivate(self.client.get("/api/public/mixin-django/"))


@override_settings(PRIVATE_RESPONSE_PATH_PREFIXES=["/api/institution/"])
class PathIsPrivateTests(SimpleTestCase):
    def test_prefix_and_its_format_suffix_variants(self):
        for path_ in (
            "/api/institution/",
            "/api/institution",
            "/api/institution/me/",
            "/api/institution.json",
            "/api/institution/me.json",
        ):
            with self.subTest(path=path_):
                self.assertTrue(path_is_private(path_))

    def test_a_longer_segment_sharing_the_prefix_is_not_covered(self):
        for path_ in ("/api/institutions/", "/api/institution-public/", "/api/"):
            with self.subTest(path=path_):
                self.assertFalse(path_is_private(path_))
