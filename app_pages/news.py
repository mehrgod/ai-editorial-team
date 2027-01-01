import streamlit as st

from ai_editorial_team.infrastructure.persistence.postgres_dashboard_repository import (
    PostgresDashboardRepository,
    PostgresDashboardRepositoryError,
)
from ai_editorial_team.presentation.dashboard_shared import (
    _render_news_run,
    _render_previous_posts,
)


st.title("AI Editorial Team")
try:
    repository = PostgresDashboardRepository.from_env()
except PostgresDashboardRepositoryError:
    st.error("News is temporarily unavailable.")
    st.stop()

try:
    latest_run = repository.get_latest_published_run()
except PostgresDashboardRepositoryError:
    st.error("News is temporarily unavailable.")
else:
    if latest_run is None:
        st.info("No published news found yet.")
    else:
        _render_news_run(repository, latest_run)

_render_previous_posts(repository, public=True)
st.page_link(
    "app_pages/admin.py",
    label="Admin Dashboard",
    icon=":material/admin_panel_settings:",
)
