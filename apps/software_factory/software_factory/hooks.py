app_name = "software_factory"
app_title = "Software Factory"
app_publisher = "ForgeZ"
app_description = "Requirements and traceability for ForgeZ"
app_email = "forge@example.com"
app_license = "mit"

add_to_apps_screen = [
    {
        "name": app_name,
        "title": app_title,
        "route": "/desk/factory-requirement",
        "has_permission": "software_factory.access.can_open_app",
    }
]

# Every minute. The controller answers "nothing changed" cheaply.
scheduler_events = {"cron": {"* * * * *": ["software_factory.sync.enqueue_all"]}}

# Added to each form without a build step.
doctype_js = {
    "Factory Project": "public/js/factory.js",
    "Factory Requirement": "public/js/factory.js",
    "Factory Work Order": "public/js/factory.js",
}
