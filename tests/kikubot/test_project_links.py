"""The project's list of permanent links: what may be stored, how a link is
updated, moved and dropped, the file, and the articles a client reads."""

from __future__ import annotations

import json

import pytest

from kikubot import project_links
from kikubot.project_links import LinkStore, Project, clean_url, links_messages

P = "dir:/home/user/project"


@pytest.fixture
def store(tmp_path, monkeypatch) -> LinkStore:
    monkeypatch.setattr(project_links, "kikubot_dir", lambda: tmp_path)
    return LinkStore()


@pytest.mark.parametrize(
    "raw,want",
    [
        ("https://example.com/a?b=c", "https://example.com/a?b=c"),
        ("  <http://host.tailnet.example:8080/> ", "http://host.tailnet.example:8080/"),
        ("javascript:alert(1)", None),
        ("file:///etc/passwd", None),
        ("example.com", None),
        ("https://", None),
        ("https://google.example@evil.example/", None),
        ("https://user:secret@example.com/", None),
        ("http://localhost:3000/", None),
        ("http://127.0.0.1:3000/", None),
        ("http://[::1/", None),
        ("https://example.com/a b", None),
        ("https://example.com/\u202ecod", None),
        ("https://example.com/" + "a" * 1000, None),
        ("", None),
    ],
)
def test_clean_url(raw, want):
    assert clean_url(raw) == want


class TestStore:
    def test_a_saved_link_survives_a_restart(self, store, tmp_path):
        link = store.save(P, "https://a.example/", "Панель", "цифры", 42)
        assert link is not None
        assert LinkStore().links(P) == [link]
        file = tmp_path / "project_links.json"
        assert file.stat().st_mode & 0o777 == 0o600

    def test_projects_are_apart(self, store):
        store.save(P, "https://a.example/", "A", "", 42)
        assert store.links("docker:helper") == []

    def test_same_address_updates(self, store):
        first = store.save(P, "https://a.example/", "A", "note", 42)
        again = store.save(P, "https://a.example/", "Better", "", 77)
        assert again.id == first.id and again.added == first.added
        assert (again.title, again.note, again.thread) == ("Better", "note", 42)
        assert len(store.links(P)) == 1

    def test_same_title_from_the_topic_is_the_link_moved(self, store):
        first = store.save(P, "https://old.example/", "Dashboard", "", 42)
        moved = store.save(P, "https://new.example/", "dashboard", "", 42)
        assert moved.id == first.id
        assert [x.url for x in store.links(P)] == ["https://new.example/"]

    def test_same_title_from_another_topic_is_another_link(self, store):
        store.save(P, "https://one.example/", "Dashboard", "", 42)
        store.save(P, "https://two.example/", "Dashboard", "", 43)
        assert len(store.links(P)) == 2

    def test_no_title_shows_the_host(self, store):
        assert store.save(P, "https://a.example/x", " ", "", 42).title == "a.example"

    def test_full_list_refuses_new_but_updates_old(self, store, monkeypatch):
        monkeypatch.setattr(project_links, "MAX_LINKS", 1)
        store.save(P, "https://a.example/", "A", "", 42)
        assert store.save(P, "https://b.example/", "B", "", 42) is None
        assert store.save(P, "https://a.example/", "A2", "", 42) is not None

    def test_drop_by_address_and_by_id(self, store):
        a = store.save(P, "https://a.example/", "A", "", 42)
        b = store.save(P, "https://b.example/", "B", "", 42)
        assert store.drop(P, url="https://a.example/") == a
        assert store.drop(P, link_id=b.id) == b
        assert store.drop(P, link_id=b.id) is None
        assert store.drop(P) is None
        assert LinkStore().links(P) == []

    def test_a_damaged_file_is_kept_aside(self, store, tmp_path):
        (tmp_path / "project_links.json").write_text('{"projects": {"x": [{')
        store.save(P, "https://a.example/", "A", "", 42)
        (aside,) = tmp_path.glob("project_links.json.bad-*")
        assert aside.read_text().startswith('{"projects"')
        assert len(LinkStore().links(P)) == 1


class TestMessages:
    PROJECT = Project(P, "project")

    def test_empty_list_is_one_article(self):
        ((rid, text),) = links_messages(self.PROJECT, [])
        data = json.loads(text)
        assert rid == "links.v1.json"
        assert data["links"] == [] and data["parts"] == 1 and data["v"] == 1
        assert data["project"] == "project" and data["key"] == self.PROJECT.key
        assert "/home/user" not in text  # the folder stays private

    def test_a_long_list_is_split_into_whole_articles(self, store, monkeypatch):
        now = iter(range(1000, 2000))
        monkeypatch.setattr(project_links.time, "time", lambda: next(now))
        for n in range(60):
            store.save(P, f"https://a.example/{n}", f"Ссылка 📈 {n}", "п" * 150, 42)
        links = store.links(P)
        messages = links_messages(self.PROJECT, links)
        assert [rid for rid, _ in messages][:3] == [
            "links.v1.json",
            "links.v1.2.json",
            "links.v1.3.json",
        ]
        assert all(len(t.encode("utf-16-le")) // 2 <= 4096 for _, t in messages)
        parsed = [json.loads(t) for _, t in messages]
        assert parsed[0]["parts"] == len(messages)
        ids = [link["id"] for part in parsed for link in part["links"]]
        assert ids == [link.id for link in links]  # all of them, newest first
        assert parsed[0]["links"][0]["title"] == "Ссылка 📈 59"

    def test_the_longest_links_fit_the_answer(self, store):
        for n in range(project_links.MAX_LINKS):
            url = f"https://a.example/{n}/".ljust(project_links.MAX_URL_CHARS, "a")
            assert store.save(P, url, f"{n} " + "т" * 200, "з" * 300, 42)
        messages = links_messages(self.PROJECT, store.links(P))
        assert len(messages) <= 50
        shown = sum(len(json.loads(t)["links"]) for _, t in messages)
        assert shown == project_links.MAX_LINKS
