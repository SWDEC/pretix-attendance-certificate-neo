import re

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.test import RequestFactory
from django.urls import reverse
from django.utils.translation import get_language, override
from django_scopes import scopes_disabled
from pretix.base.models import LogEntry, Organizer, Team, User

from pretix_attendance_certificate_neo.models import (
    AttendanceCertificateLayout,
    LayoutActivation,
)
from pretix_attendance_certificate_neo.signals import control_nav_organizer_import


def _list_url(event):
    return reverse(
        "plugins:pretix_attendance_certificate_neo:organizer.layouts",
        kwargs={"organizer": event.organizer.slug},
    )


def _add_url(event):
    return reverse(
        "plugins:pretix_attendance_certificate_neo:organizer.layouts.add",
        kwargs={"organizer": event.organizer.slug},
    )


def _delete_url(event, layout):
    return reverse(
        "plugins:pretix_attendance_certificate_neo:organizer.layouts.delete",
        kwargs={"organizer": event.organizer.slug, "layout": layout.pk},
    )


def _copy_url(event, layout):
    return reverse(
        "plugins:pretix_attendance_certificate_neo:organizer.layouts.copy",
        kwargs={"organizer": event.organizer.slug, "layout": layout.pk},
    )


def _update_url(event, layout):
    return reverse(
        "plugins:pretix_attendance_certificate_neo:organizer.layouts.update",
        kwargs={"organizer": event.organizer.slug, "layout": layout.pk},
    )


def _editor_url(event, layout):
    return reverse(
        "plugins:pretix_attendance_certificate_neo:edit",
        kwargs={
            "organizer": event.organizer.slug,
            "event": event.slug,
            "layout": layout.pk,
        },
    )


@pytest.mark.django_db
def test_list_links_to_editor_via_anchor_event(
    organizer_client, event, organizer_layout
):
    response = organizer_client.get(_list_url(event))
    assert _editor_url(event, organizer_layout) in response.rendered_content


@pytest.mark.django_db
def test_list_name_links_to_editor(organizer_client, event, organizer_layout):
    content = organizer_client.get(_list_url(event)).rendered_content
    href = re.escape(_editor_url(event, organizer_layout))
    pattern = rf'<strong>\s*<a href="{href}">\s*{re.escape(organizer_layout.name)}'
    assert re.search(pattern, content)


@pytest.mark.django_db
def test_list_shows_which_events_use_a_template(
    organizer_client, event, organizer_layout
):
    with scopes_disabled():
        organizer_layout.active_events.add(event)
    response = organizer_client.get(_list_url(event))
    assert event.name in response.rendered_content
    assert "Not used by any event yet" not in response.rendered_content


@pytest.mark.django_db
def test_list_shows_not_used_hint_when_inactive(
    organizer_client, event, organizer_layout
):
    response = organizer_client.get(_list_url(event))
    assert "Not used by any event yet" in response.rendered_content


@pytest.mark.django_db
def test_list_requires_organizer_permission(client, event):
    with scopes_disabled():
        user = User.objects.create_user("noperm@dummy.dummy", "noperm")
        team = Team.objects.create(organizer=event.organizer)
        team.members.add(user)
    client.force_login(user)
    response = client.get(_list_url(event))
    assert response.status_code != 200


@pytest.mark.django_db
def test_list_shows_organizer_layouts(organizer_client, event, organizer_layout):
    response = organizer_client.get(_list_url(event))
    assert response.status_code == 200
    assert organizer_layout.name in response.rendered_content


@pytest.mark.django_db
def test_list_does_not_show_event_owned_layouts(organizer_client, event, layout):
    response = organizer_client.get(_list_url(event))
    assert response.status_code == 200
    assert layout.name not in response.rendered_content


@pytest.mark.django_db
def test_duplicate_organizer_layout(
    organizer_client, event, organizer_layout, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    source = organizer_layout
    source.layout = "[]"
    source.mail_subject = {"en": "Subject", "de": "Betreff"}
    source.mail_text = {"en": "Body", "de": "Text"}
    background = b"%PDF-1.4"
    with scopes_disabled():
        source.background.save("background.pdf", ContentFile(background))
        checkin_list = event.checkin_lists.create(name="Passed")
        activation = LayoutActivation.objects.create(
            event=event, layout=source, checkin_list=checkin_list
        )
        event.plugins = ""
        event.save()

    url = _copy_url(event, source)
    page = organizer_client.get(_list_url(event))
    assert url in page.rendered_content
    assert 'aria-label="Duplicate template"' in page.rendered_content
    assert organizer_client.get(url).status_code == 405
    response = organizer_client.post(url, follow=True)
    assert response.redirect_chain == [(_list_url(event), 302)]
    assert 'The template was copied as "Organizer-wide (copy)".' in [
        str(message) for message in response.context["messages"]
    ]

    with scopes_disabled():
        copy = AttendanceCertificateLayout.objects.exclude(pk=source.pk).get()
        assert (copy.organizer_id, copy.event_id) == (event.organizer_id, None)
        assert copy.name == "Organizer-wide (copy)"
        assert copy.layout == source.layout
        assert copy.mail_subject == source.mail_subject
        assert copy.mail_text == source.mail_text
        assert copy.background.name != source.background.name
        with copy.background.open("rb") as copied_background:
            assert copied_background.read() == background
        assert not LayoutActivation.objects.filter(layout=copy).exists()
        activation.refresh_from_db()
        assert activation.active
        assert activation.checkin_list_id == checkin_list.pk
        entry = LogEntry.objects.get(action_type__endswith="layout.copied")
        assert entry.object_id == copy.pk
        assert entry.organizer_id == event.organizer_id
        assert entry.parsed_data["source_id"] == source.pk


@pytest.mark.django_db
@pytest.mark.parametrize("base_name", ["Organizer-wide", "A" * 190])
def test_duplicate_uses_available_names(
    organizer_client, event, organizer_layout, base_name
):
    first_name = base_name[:183] + " (copy)"
    with scopes_disabled():
        organizer_layout.name = base_name
        organizer_layout.save()
        collision = (
            f" {first_name.lower()} " if len(first_name) < 189 else first_name.lower()
        )
        AttendanceCertificateLayout.objects.create(
            organizer=event.organizer, name=collision
        )

    url = _copy_url(event, organizer_layout)
    assert organizer_client.post(url).status_code == 302
    assert organizer_client.post(url).status_code == 302

    with scopes_disabled():
        names = set(
            event.organizer.attendance_certificate_layouts.values_list(
                "name", flat=True
            )
        )
    assert names == {
        base_name,
        collision,
        base_name[:181] + " (copy 2)",
        base_name[:181] + " (copy 3)",
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("source_suffix", "expected_number"),
    [(" (copy)", 3), (" (copy 4)", 5), (" (copy 4) (copy)", 5)],
)
def test_duplicate_an_organizer_copy(
    organizer_client, event, organizer_layout, source_suffix, expected_number
):
    base_name = organizer_layout.name
    organizer_layout.name = base_name + source_suffix
    organizer_layout.save()
    AttendanceCertificateLayout.objects.create(
        organizer=event.organizer, name=f"{base_name} (copy 2)"
    )

    response = organizer_client.post(_copy_url(event, organizer_layout))

    assert response.url == _list_url(event)
    assert event.organizer.attendance_certificate_layouts.filter(
        name=f"{base_name} (copy {expected_number})"
    ).exists()


@pytest.mark.django_db
def test_duplicate_continues_numbering_across_locales(
    organizer_layout, monkeypatch, settings
):
    settings.LANGUAGES = [("en", "English"), ("de", "German")]
    translations = {
        " (copy)": " (Kopie)",
        " (copy %(number)s)": " (Kopie %(number)s)",
    }

    def translate(message):
        return translations.get(message, message) if get_language() == "de" else message

    monkeypatch.setattr("pretix_attendance_certificate_neo.models.gettext", translate)
    with override("de"):
        first = organizer_layout.duplicate_for_organizer()
        assert first.name == f"{organizer_layout.name} (Kopie)"
    with override("en"):
        second = first.duplicate_for_organizer()
        assert second.name == f"{organizer_layout.name} (copy 2)"
        assert organizer_layout.duplicate_for_organizer().name == (
            f"{organizer_layout.name} (copy 3)"
        )


@pytest.mark.django_db
@pytest.mark.parametrize("vanishes_during_copy", [False, True])
def test_duplicate_with_missing_background(
    organizer_client,
    event,
    organizer_layout,
    settings,
    tmp_path,
    monkeypatch,
    vanishes_during_copy,
):
    settings.MEDIA_ROOT = tmp_path
    organizer_layout.background = "pub/missing/background.pdf"
    organizer_layout.save()
    if vanishes_during_copy:
        monkeypatch.setattr(FileSystemStorage, "exists", lambda self, name: True)

    response = organizer_client.post(_copy_url(event, organizer_layout), follow=True)
    assert "background PDF is missing" in response.rendered_content
    with scopes_disabled():
        assert AttendanceCertificateLayout.objects.count() == 1
        assert not LogEntry.objects.filter(
            action_type__endswith="layout.copied"
        ).exists()


@pytest.mark.django_db
def test_duplicate_rejects_out_of_scope_templates(organizer_client, event, layout):
    with scopes_disabled():
        other = Organizer.objects.create(name="Other", slug="other")
        foreign_layout = AttendanceCertificateLayout.objects.create(
            organizer=other, name="Foreign"
        )
    for source in (layout, foreign_layout):
        assert organizer_client.post(_copy_url(event, source)).status_code == 404
    assert AttendanceCertificateLayout.objects.count() == 2


@pytest.mark.django_db
def test_duplicate_requires_organizer_permission(
    logged_in_client, event, organizer_layout
):
    assert logged_in_client.post(_copy_url(event, organizer_layout)).status_code == 403
    assert AttendanceCertificateLayout.objects.count() == 1


@pytest.mark.django_db
def test_create_organizer_layout(organizer_client, event):
    response = organizer_client.post(_add_url(event), {"name": "Kompetenznachweis"})
    assert response.status_code == 302

    with scopes_disabled():
        created = AttendanceCertificateLayout.objects.get(
            organizer=event.organizer, name="Kompetenznachweis"
        )
        assert created.event_id is None


@pytest.mark.django_db
def test_update_organizer_layout_name_and_mail_text(
    organizer_client, event, organizer_layout
):
    response = organizer_client.post(
        _update_url(event, organizer_layout),
        {
            "name": "Renamed template",
            "mail_subject_0": "New subject",
            "mail_text_0": "New body",
        },
    )
    assert response.status_code == 302
    with scopes_disabled():
        organizer_layout.refresh_from_db()
        assert organizer_layout.name == "Renamed template"
        assert str(organizer_layout.mail_subject) == "New subject"
        assert str(organizer_layout.mail_text) == "New body"


@pytest.mark.django_db
def test_update_organizer_layout_requires_permission(client, event, organizer_layout):
    with scopes_disabled():
        user = User.objects.create_user("noperm2@dummy.dummy", "noperm2")
        Team.objects.create(organizer=event.organizer).members.add(user)
    client.force_login(user)
    response = client.post(_update_url(event, organizer_layout), {"name": "Hijacked"})
    assert response.status_code != 200
    with scopes_disabled():
        organizer_layout.refresh_from_db()
        assert organizer_layout.name != "Hijacked"


@pytest.mark.django_db
def test_list_links_name_to_update_view(organizer_client, event, organizer_layout):
    response = organizer_client.get(_list_url(event))
    assert _update_url(event, organizer_layout) in response.rendered_content


@pytest.mark.django_db
def test_delete_organizer_layout(organizer_client, event, organizer_layout):
    response = organizer_client.post(_delete_url(event, organizer_layout))
    assert response.status_code == 302
    with scopes_disabled():
        assert not AttendanceCertificateLayout.objects.filter(
            pk=organizer_layout.pk
        ).exists()


def _nav_request(event, user):
    from django.contrib.sessions.backends.db import SessionStore

    rf = RequestFactory()
    request = rf.get(_list_url(event))
    request.user = user
    request.session = SessionStore()
    return request


@pytest.mark.django_db
def test_nav_entry_hidden_without_permission(event):
    with scopes_disabled():
        user = User.objects.create_user("noperm@dummy.dummy", "noperm")
        Team.objects.create(organizer=event.organizer).members.add(user)
    entries = control_nav_organizer_import(
        None, request=_nav_request(event, user), organizer=event.organizer
    )
    assert entries == []


@pytest.mark.django_db
def test_nav_entry_hidden_without_active_event(event):
    with scopes_disabled():
        user = User.objects.create_user("orgadmin2@dummy.dummy", "orgadmin2")
        Team.objects.create(
            organizer=event.organizer, can_change_organizer_settings=True
        ).members.add(user)
        event.plugins = ""
        event.save()
    with scopes_disabled():
        entries = control_nav_organizer_import(
            None, request=_nav_request(event, user), organizer=event.organizer
        )
    assert entries == []


@pytest.mark.django_db
def test_nav_entry_shown_with_permission_and_active_event(organizer_client, event):
    with scopes_disabled():
        user = User.objects.get(email="orgadmin@dummy.dummy")
        entries = control_nav_organizer_import(
            None, request=_nav_request(event, user), organizer=event.organizer
        )
    assert len(entries) == 1
    assert entries[0]["label"] == "Certificate templates"
    assert entries[0]["icon"] == "id-card"
