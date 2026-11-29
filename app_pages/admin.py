from ai_editorial_team.presentation.dashboard_auth import require_admin


require_admin()

# Load the administrative renderer only after server-side authorization succeeds.
from ai_editorial_team.presentation.dashboard_admin import render

render()
