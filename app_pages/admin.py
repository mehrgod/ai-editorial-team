# Phase 2: add the authentication and authorization guard here, before importing
# and calling the admin renderer. No administrative data or AWS clients load above it.
from ai_editorial_team.presentation.dashboard_admin import render

render()
