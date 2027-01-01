from datetime import date, datetime, time
from decimal import Decimal
from typing import Literal

import streamlit as st

from ai_editorial_team.infrastructure.research.rss_agents import _valid_source_url
from ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository import (
    DASHBOARD_TIMEZONE,
    PostgresDashboardRepository,
    PostgresDashboardRepositoryError,
)


def _render_stories(
    stories, *, heading: str, empty_message: str, include_editorial_reason: bool = True
) -> None:
    st.header(heading)
    if not stories:
        st.info(empty_message)
        return

    for story in stories:
        with st.container(border=True):
            st.caption(f"Rank {story['rank']} · {story['domain']}")
            st.subheader(story["headline"])
            st.write(story["summary"])
            if include_editorial_reason:
                with st.expander("Editorial reason"):
                    st.write(story["editorial_reason"])


def _render_publishing_status(
    publications_by_platform,
    *,
    heading: str = "Publishing Status",
) -> None:
    st.header(heading)
    instagram_column, x_column = st.columns(2)
    with instagram_column:
        _render_publication("Instagram", publications_by_platform.get("instagram"))
    with x_column:
        _render_publication("X", publications_by_platform.get("x"))


def _render_publication(label, publication, *, public: bool = False) -> None:
    if public:
        if publication and publication["status"] == "published" and publication["url"]:
            st.link_button(f"View on {label}", publication["url"])
        return

    with st.container(border=True):
        st.subheader(label)
        if publication is None:
            st.write("Status: Not available")
            return

        st.write(f"Status: {_display_status(publication['status'])}")
        if publication["url"]:
            st.link_button("Open publication", publication["url"])
        if publication["published_at"]:
            st.write(f"Published: {_format_datetime(publication['published_at'])}")


def _render_previous_posts(
    repository: PostgresDashboardRepository, *, public: bool = False
) -> None:
    date_key = "news_previous_posts_date" if public else "previous_posts_date"
    run_key = "news_previous_posts_run" if public else "previous_posts_run"
    st.header("Previous editions" if public else "Previous Posts")
    selected_date = st.date_input(
        "Edition date" if public else "Select date",
        value=None,
        max_value=datetime.now(DASHBOARD_TIMEZONE).date(),
        key=date_key,
        on_change=_reset_previous_run,
        args=(run_key,),
        width=220 if public else "stretch",
    )
    if not isinstance(selected_date, date):
        return

    try:
        runs = (
            repository.get_runs_for_date(selected_date, published_only=True)
            if public
            else repository.get_runs_for_date(selected_date)
        )
    except PostgresDashboardRepositoryError as exc:
        st.error("News is temporarily unavailable." if public else str(exc))
        return

    if not runs:
        st.info("No posts found for this date.")
        return

    selected_run = runs[0]
    if len(runs) > 1:
        selected_index = st.selectbox(
            "Select run time",
            options=range(len(runs)),
            format_func=lambda index: _format_run_option(runs[index], public=public),
            key=run_key,
        )
        if selected_index is not None:
            selected_run = runs[selected_index]

    if public:
        _render_news_run(repository, selected_run)
        return

    try:
        stories = repository.get_stories(selected_run["id"])
        publications = repository.get_publications(selected_run["id"])
    except PostgresDashboardRepositoryError as exc:
        st.error(str(exc))
        return

    publications_by_platform = {
        publication["platform"].lower(): publication for publication in publications
    }
    st.caption(f"Run started: {_format_datetime(selected_run['started_at'])}")
    _render_stories(
        stories,
        heading="Selected Day's Stories",
        empty_message="No stories were stored for this run.",
    )
    _render_publishing_status(
        publications_by_platform,
        heading="Selected Day's Publishing Status",
    )


def _publication_status(publication) -> str:
    if publication is None:
        return "Not available"
    return _display_status(publication["status"])


def _display_status(status: str | None) -> str:
    if not status:
        return "Not available"
    return status.replace("_", " ").title()


def _format_datetime(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.astimezone(DASHBOARD_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S %Z")


def _format_duration(value: Decimal | float | None) -> str:
    if value is None:
        return "—"
    return f"{float(value):.2f} s"


def _format_posting_time(value: time) -> str:
    return value.strftime("%I:%M %p").lstrip("0")


def _format_run_option(run, *, public: bool = False) -> str:
    started_at = run["started_at"].astimezone(DASHBOARD_TIMEZONE)
    if public:
        return started_at.strftime("%I:%M:%S %p %Z").lstrip("0")
    return (
        f"{started_at.strftime('%I:%M %p').lstrip('0')} "
        f"{started_at.strftime('%Z')} · {_display_status(run['status'])}"
    )


def _reset_previous_run(run_key: str) -> None:
    if run_key == "previous_posts_run":
        from ai_editorial_team.presentation.dashboard_auth import require_admin

        require_admin()
    st.session_state[run_key] = 0


def _render_news_run(repository: PostgresDashboardRepository, run) -> None:
    try:
        publications = repository.get_publications(run["id"])
        published = {
            item["platform"].lower(): item
            for item in publications
            if item["status"] == "published"
            and item["platform"].lower() in {"instagram", "x"}
        }
        if not published:
            st.info("No published news found yet.")
            return
        stories = repository.get_stories(run["id"])
    except PostgresDashboardRepositoryError:
        st.error("News is temporarily unavailable.")
        return

    publication_times = [
        item["published_at"]
        for item in published.values()
        if item.get("published_at") is not None
    ]
    edition_time = max(publication_times) if publication_times else run.get("started_at")
    if edition_time is not None:
        label = "Published" if publication_times else "Run started"
        st.caption(f"{label}: {_format_datetime(edition_time)}")

    _render_news_stories(sorted(stories, key=lambda story: story["rank"])[:3])
    with st.container(horizontal=True):
        for platform, label in (("instagram", "Instagram"), ("x", "X")):
            _render_publication(label, published.get(platform), public=True)


def _render_news_stories(stories) -> None:
    if not stories:
        st.info("No stories available.")
        return

    _render_news_story(stories[0], lead=True)
    if len(stories) > 1:
        for column, story in zip(st.columns(2, gap="large"), stories[1:]):
            with column:
                _render_news_story(story)


def _render_news_story(story, *, lead: bool = False) -> None:
    colors: dict[str, Literal["green", "blue", "orange", "gray"]] = {
        "Finance": "green", "Artificial Intelligence": "blue", "Sports": "orange"
    }
    with st.container(border=True):
        st.badge(story["domain"], color=colors.get(story["domain"], "gray"))
        if lead:
            st.header(story["headline"], anchor=False)
        else:
            st.subheader(story["headline"], anchor=False)
        st.write(story["summary"])
        source_url = _valid_source_url(story.get("source_url"))
        if source_url is not None:
            st.link_button("Read original story", source_url)
