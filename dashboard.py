import streamlit as st


def main() -> None:
    st.set_page_config(page_title="AI Editorial Team", layout="wide")

    # Re-save history widget values so Streamlit retains each page's selections
    # when its widgets are absent during navigation to the other page.
    for key in (
        "previous_posts_date",
        "previous_posts_run",
        "news_previous_posts_date",
        "news_previous_posts_run",
    ):
        if key in st.session_state:
            st.session_state[key] = st.session_state[key]

    page = st.navigation(
        [
            st.Page(
                "app_pages/news.py",
                title="News",
                icon=":material/newspaper:",
                default=True,
            ),
            st.Page(
                "app_pages/admin.py",
                title="Admin Dashboard",
                icon=":material/admin_panel_settings:",
                url_path="admin",
            ),
        ]
    )
    st.set_page_config(
        initial_sidebar_state="collapsed" if page.url_path == "" else "auto"
    )
    page.run()


if __name__ == "__main__":
    main()
