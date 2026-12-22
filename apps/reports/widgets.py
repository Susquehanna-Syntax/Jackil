"""The registry of report card kinds.

Each entry describes one card the builder can offer: what it shows, how the
number is worked out, which chart families it renders as, and its default
size on the report grid. ``QUERIES`` maps each kind to the function in
``apps.reports.queries`` that produces its data; every query takes the
report's source (tickets, projects or pages) and its window.

Four optional keys steer rendering: ``per_person`` (a line per colleague,
so the query also gets ``staff``), ``source`` (``"tickets"`` by default,
``"projects"``, ``"wiki"`` or ``"crm"``), ``needs`` (see ``access.py`` — who
may see the card at all) and ``money`` (the numbers are amounts).

``family`` is how the query answers: ``days`` for one series per day over
the range, ``rows`` for a list of ``(label, number)``, and ``groups`` for
labels that are not days — sprints — with several series, rendered like
``days``. ``group`` places a kind in the picker rail.
"""

from apps.reports import queries

GROUPS = ("tickets", "sla", "people", "projects", "wiki", "crm")

REPORT_WIDGETS: dict[str, dict] = {
    "ticket_volume": {
        "title": "Ticket volume",
        "description": ("Tickets created and resolved per day, over the report's range."),
        "chart": "line",
        "family": "days",
        "charts": ["line", "bar", "table"],
        "x_label": "Day",
        "y_label": "Tickets",
        "how": (
            "Tickets are counted on the day they were created. A ticket "
            "counts as resolved on the day it was closed."
        ),
        "size": {"w": 6, "h": 4},
        "group": "tickets",
    },
    "status_mix": {
        "title": "Status mix",
        "description": "How many tickets are in each status right now.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "table"],
        "x_label": "Status",
        "y_label": "Tickets",
        "how": (
            "Every ticket in the report's sources is counted once, under the status it holds now."
        ),
        "size": {"w": 6, "h": 4},
        "group": "tickets",
    },
    "priority_mix": {
        "title": "Priority mix",
        "description": "Open tickets by priority.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "table"],
        "x_label": "Priority",
        "y_label": "Open tickets",
        "how": (
            "Only open tickets are counted — every ticket that is not "
            "resolved or closed — under its current priority."
        ),
        "size": {"w": 6, "h": 4},
        "group": "tickets",
    },
    "sla_compliance": {
        "title": "SLA compliance",
        "description": ("Share of tickets closed each day that met their resolution deadline."),
        "chart": "line",
        "family": "days",
        "charts": ["line", "bar", "table"],
        "x_label": "Day",
        "y_label": "Within SLA (%)",
        "how": (
            "For each day, of the tickets with a resolution deadline that "
            "closed that day and are finished, the share closed on time. "
            "Days with no such tickets are left blank."
        ),
        "size": {"w": 6, "h": 4},
        "group": "sla",
    },
    "first_response_time": {
        "title": "First response time",
        "description": ("Median hours from ticket creation to the first response, per day."),
        "chart": "line",
        "family": "days",
        "charts": ["line", "bar", "table"],
        "x_label": "Day",
        "y_label": "Hours",
        "how": (
            "Tickets are grouped by the day they were created. Each day "
            "shows the median hours to first response; tickets nobody has "
            "responded to are skipped."
        ),
        "size": {"w": 6, "h": 4},
        "group": "sla",
    },
    "resolution_time": {
        "title": "Resolution time",
        "description": ("Median hours from ticket creation to closure, per day of closure."),
        "chart": "line",
        "family": "days",
        "charts": ["line", "bar", "table"],
        "x_label": "Day",
        "y_label": "Hours",
        "how": (
            "Tickets are grouped by the day they were closed. Each day "
            "shows the median hours between creation and closure."
        ),
        "size": {"w": 6, "h": 4},
        "group": "sla",
    },
    "csat": {
        "needs": "csat",
        "title": "Satisfaction",
        "description": "Average satisfaction score per day of rating.",
        "chart": "line",
        "family": "days",
        "charts": ["line", "bar", "table"],
        "x_label": "Day",
        "y_label": "Average score",
        "how": (
            "Ratings are grouped by the day they were given. Each day shows "
            "the average score of the ratings filed that day; days with no "
            "ratings are left blank."
        ),
        "size": {"w": 6, "h": 4},
        "group": "people",
    },
    "agent_load": {
        "per_person": True,
        "title": "Agent load",
        "description": "Open tickets currently assigned to each agent.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "table"],
        "x_label": "Agent",
        "y_label": "Open tickets",
        "how": (
            "Every agent and admin is listed with the open tickets assigned "
            "to them now, most loaded first."
        ),
        "size": {"w": 6, "h": 4},
        "group": "people",
    },
    "agent_performance": {
        "per_person": True,
        "title": "Agent performance",
        "description": (
            "Tickets closed, median resolution hours, SLA met share and "
            "average CSAT per agent, over the report's range."
        ),
        "chart": "table",
        "family": "groups",
        "charts": ["table", "bar"],
        "x_label": "Agent",
        "y_label": "Resolved",
        "how": (
            "Every agent and admin is listed with the tickets they closed "
            "in the window, the median hours those took, the share of them "
            "the SLA judged met, and the average score of the ratings their "
            "tickets received in the window. A value with nothing to measure "
            "is left blank."
        ),
        "size": {"w": 6, "h": 4},
        "group": "people",
    },
    "backlog_age": {
        "title": "Backlog age",
        "description": "Open tickets grouped by how long they have been waiting.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "table"],
        "x_label": "Age",
        "y_label": "Open tickets",
        "how": (
            "Every ticket that is not resolved or closed is counted once, "
            "under the age of its creation: up to a day, up to three days, "
            "up to a week, and a week or older."
        ),
        "size": {"w": 6, "h": 4},
        "group": "tickets",
    },
    "department_breakdown": {
        "title": "Department breakdown",
        "description": (
            "Tickets created and resolved in the window, and open now, per department."
        ),
        "chart": "bar",
        "family": "groups",
        "charts": ["bar", "table"],
        "x_label": "Department",
        "y_label": "Tickets",
        "how": (
            "Each department is counted three ways: tickets created in the "
            "window, tickets closed in it, and tickets still open. Tickets "
            "without a department sit under Unassigned."
        ),
        "size": {"w": 6, "h": 4},
        "group": "tickets",
    },
    "velocity": {
        "title": "Velocity",
        "description": "Points committed against points completed, sprint by sprint.",
        "chart": "bar",
        "family": "groups",
        "charts": ["bar", "line", "table"],
        "x_label": "Sprint",
        "y_label": "Points",
        "how": (
            "The report's first project is shown on its own. Each closed "
            "sprint counts the points of the issues that were in it, and the "
            "points of those finished by the time it closed."
        ),
        "size": {"w": 6, "h": 4},
        "group": "projects",
        "source": "projects",
    },
    "burndown": {
        "title": "Burndown",
        "description": "Points still open in the current sprint, day by day.",
        "chart": "line",
        "family": "groups",
        "charts": ["line", "bar"],
        "x_label": "Day",
        "y_label": "Points left",
        "how": (
            "The report's first project is shown on its own, using its active "
            "sprint. Each day shows the points that were still not done at the "
            "end of that day."
        ),
        "size": {"w": 6, "h": 4},
        "group": "projects",
        "source": "projects",
    },
    "cost_by_project": {
        "title": "Cost by project",
        "description": "Money spent on finished work, per project.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "table"],
        "x_label": "Project",
        "y_label": "Spent",
        "how": (
            "Every finished issue outside the epics is priced from its points "
            "and the pay of whoever completed it, and added up per project. "
            "Issues we cannot price are left out."
        ),
        "size": {"w": 6, "h": 4},
        "group": "projects",
        "source": "projects",
        "needs": "cost",
        "money": True,
    },
    "cost_by_sprint": {
        "title": "Cost by sprint",
        "description": "Money spent on finished work, per closed sprint.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "line", "table"],
        "x_label": "Sprint",
        "y_label": "Spent",
        "how": (
            "Closed sprints are shown oldest first, the latest twelve at most. "
            "Each sprint adds up the price of the finished issues outside the "
            "epics that sat in it."
        ),
        "size": {"w": 6, "h": 4},
        "group": "projects",
        "source": "projects",
        "needs": "cost",
        "money": True,
    },
    "cost_per_point": {
        "title": "Cost per point",
        "description": "What a story point of finished work costs, per person.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "table"],
        "x_label": "Person",
        "y_label": "Cost per point",
        "how": (
            "For each person we can price, the cost of their finished work is "
            "divided by its story points. People with no points are left out."
        ),
        "size": {"w": 6, "h": 4},
        "group": "projects",
        "source": "projects",
        "needs": "rates",
        "money": True,
    },
    "wiki_activity": {
        "title": "Wiki activity",
        "description": "Pages created and edited per day, over the report's range.",
        "chart": "line",
        "family": "days",
        "charts": ["line", "bar", "table"],
        "x_label": "Day",
        "y_label": "Pages",
        "how": (
            "Pages count on the day they were created. An edit is a later "
            "saved version of a page, counted on the day it was saved."
        ),
        "size": {"w": 6, "h": 4},
        "group": "wiki",
        "source": "wiki",
    },
    "wiki_top_pages": {
        "title": "Most-read pages",
        "description": "The ten wiki pages with the most views.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "table"],
        "x_label": "Page",
        "y_label": "Views",
        "how": (
            "Every page carries its running view count. The ten highest are "
            "shown, most-read first; equal counts go alphabetical by title."
        ),
        "size": {"w": 6, "h": 4},
        "group": "wiki",
        "source": "wiki",
    },
    "crm_revenue_by_month": {
        "title": "Revenue by month",
        "description": "What was invoiced and what was received, month by month.",
        "chart": "bar",
        "family": "groups",
        "charts": ["bar", "line", "table"],
        "x_label": "Month",
        "y_label": "Amount",
        "how": (
            "Invoices count in the month they were sent, with tax and less credit "
            "notes; payments in the month they came in, less refunds. The first "
            "month is counted in full. A month with nothing is left blank."
        ),
        "size": {"w": 6, "h": 4},
        "group": "crm",
        "source": "crm",
        "needs": "crm",
        "money": True,
    },
    "crm_revenue_by_client": {
        "title": "Revenue by client",
        "description": "What each client paid over the report's range.",
        "chart": "bar",
        "family": "rows",
        "charts": ["bar", "table"],
        "x_label": "Client",
        "y_label": "Received",
        "how": (
            "The payments of each client, less refunds, with the largest first. "
            "Credit notes are not payments."
        ),
        "size": {"w": 6, "h": 4},
        "group": "crm",
        "source": "crm",
        "needs": "crm",
        "money": True,
    },
    "crm_deals_by_source": {
        "title": "Deals by source",
        "description": "Deals won and lost over the report's range, by where they came from.",
        "chart": "bar",
        "family": "groups",
        "charts": ["bar", "table"],
        "x_label": "Source",
        "y_label": "Deals",
        "how": (
            "Each deal is counted once, on the day it was closed. Sources with no "
            "closed deals are left out."
        ),
        "size": {"w": 6, "h": 4},
        "group": "crm",
        "source": "crm",
        "needs": "crm",
    },
    "crm_tickets_by_client": {
        "title": "Tickets by client",
        "description": "Tickets created and resolved in the window, and open now, per client.",
        "chart": "bar",
        "family": "groups",
        "charts": ["bar", "table"],
        "x_label": "Client",
        "y_label": "Tickets",
        "how": (
            "Each client company you work for is counted three ways: tickets created "
            "in the window, tickets closed in it, and tickets still open."
        ),
        "size": {"w": 6, "h": 4},
        "group": "crm",
        "source": "crm",
        "needs": "crm",
    },
    "crm_contract_hours": {
        "title": "Contract hours",
        "description": "Hours used and agreed on, for each running contract.",
        "chart": "bar",
        "family": "groups",
        "charts": ["bar", "table"],
        "x_label": "Contract",
        "y_label": "Hours",
        "how": (
            "Billable time on the company's tickets: this month's for a monthly "
            "contract, with the hours carried over, and all of it for a block."
        ),
        "size": {"w": 6, "h": 4},
        "group": "crm",
        "source": "crm",
        "needs": "crm",
    },
    "crm_aging": {
        "title": "Owed by age",
        "description": "What each client owes, by how late it is.",
        "chart": "table",
        "family": "groups",
        "charts": ["table", "bar"],
        "x_label": "Client",
        "y_label": "Amount",
        "how": ("What is still to be paid of every sent invoice, by the days since it was due."),
        "size": {"w": 6, "h": 4},
        "group": "crm",
        "source": "crm",
        "needs": "crm",
        "money": True,
    },
}


def _crm(name):
    """A query of the CRM, which is an optional app. Its source is the reader:
    everybody sees the companies they work for."""

    def query(user, start, end):
        from apps.crm import figures

        return getattr(figures, name)(user, start, end)

    return query


QUERIES = {
    "ticket_volume": queries.ticket_volume,
    "status_mix": queries.status_mix,
    "priority_mix": queries.priority_mix,
    "sla_compliance": queries.sla_compliance,
    "first_response_time": queries.first_response_time,
    "resolution_time": queries.resolution_time,
    "csat": queries.csat,
    "agent_load": queries.agent_load,
    "agent_performance": queries.agent_performance_card,
    "backlog_age": queries.backlog_age_card,
    "department_breakdown": queries.department_breakdown_card,
    "velocity": queries.velocity,
    "burndown": queries.burndown,
    "cost_by_project": queries.cost_by_project,
    "cost_by_sprint": queries.cost_by_sprint,
    "cost_per_point": queries.cost_per_point,
    "wiki_activity": queries.wiki_activity,
    "wiki_top_pages": queries.wiki_top_pages,
    "crm_revenue_by_month": _crm("revenue_by_month"),
    "crm_revenue_by_client": _crm("revenue_by_client"),
    "crm_deals_by_source": _crm("deals_by_source"),
    "crm_tickets_by_client": _crm("tickets_by_client"),
    "crm_contract_hours": _crm("contract_hours"),
    "crm_aging": _crm("owed_by_age"),
}
