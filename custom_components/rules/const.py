DOMAIN = "rules"

SCHEMA_VERSION = 2

# The one rule file the panel editor manages (like HA's automations.yaml):
# new rules go here, and only rules in it are editable / deletable in the UI.
# Rules in other files of the rules directory are read-only in the editor.
UI_RULES_FILE = "rules.yaml"

# Domains for which the engine has adapters and may issue service calls.
# Any entity whose domain is NOT in this set is rejected from desired: at load time.
ACTUATABLE_DOMAINS: frozenset[str] = frozenset({
    # Core device domains
    "light",
    "switch",
    "cover",       # blinds, shutters, garage doors
    "climate",     # HVAC, thermostats
    "fan",
    "lock",
    "valve",       # water valves (same open/close semantics as cover)
    "humidifier",
    "media_player",
    "alarm_control_panel",
    # HA helper domains (input_* are user-configured helpers)
    "input_boolean",
    "input_select",
    "input_number",
    # Device entity equivalents of the helpers above
    "number",
    "select",
})
