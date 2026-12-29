"""Static consistency tests for the repository.

Nothing here starts Home Assistant. The tests read the integration's JSON and
YAML files, its source code, the documentation and the repository metadata,
and check that they agree with each other and with what hassfest, HACS and
Home Assistant expect.
"""

import ast
from collections import Counter
import datetime as dt
from importlib import metadata
import json
from pathlib import Path
import re
import sys
import tomllib
from types import SimpleNamespace
from typing import Any

from awesomeversion import AwesomeVersion, AwesomeVersionStrategy
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
import probatio
import pytest
import yaml

from custom_components.whoop_ble import BUZZ_SCHEMA, PLATFORMS
from custom_components.whoop_ble.binary_sensor import BINARY_SENSORS
from custom_components.whoop_ble.button import BUZZ
from custom_components.whoop_ble.config_flow import (
    MODE_SELECTOR,
    STORED_RECORDS_SELECTOR,
    _mode_schema,
    _standalone_schema,
)
from custom_components.whoop_ble.const import (
    ATTR_PULSES,
    CONF_LIVE_HEART_RATE,
    CONF_MODE,
    CONF_STORED_RECORDS,
    DEFAULT_BUZZ_PULSES,
    DEFAULT_MODE,
    DOMAIN,
    SERVICE_BUZZ,
    Mode,
    StoredRecords,
    device_title,
)
from custom_components.whoop_ble.diagnostics import TO_REDACT
from custom_components.whoop_ble.event import DOUBLE_TAP
from custom_components.whoop_ble.protocol import DeviceKind, carries_identity
from custom_components.whoop_ble.protocol.const import (
    GEN4_ALLOWED_COMMANDS,
    GEN5_ALLOWED_COMMANDS,
    MAX_BUZZ_PULSES,
    STRAP_NAME_PREFIX,
    UUID_GEN4_SERVICE,
    UUID_GEN5_SERVICE,
    UUID_POWERPACK_SERVICE,
    EventId,
    PacketType,
)
from custom_components.whoop_ble.sensor import SENSORS
import homeassistant
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.bluetooth.match import (
    LOCAL_NAME_MIN_MATCH_LENGTH,
    ble_device_matches,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    ATTR_DEVICE_ID,
    CONF_ADDRESS,
    EntityCategory,
    __version__ as HA_VERSION,
)
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.selector import SelectSelector
from homeassistant.util import slugify

from .common import make_service_info
from .sim import load_fixture

REPO = Path(__file__).parent.parent
INTEGRATION = REPO / "custom_components" / DOMAIN
WORKFLOWS = REPO / ".github" / "workflows"
FIXTURES = REPO / "tests" / "fixtures"
HA_COMPONENTS = Path(homeassistant.__file__).parent / "components"

# The documentation: what users read, the releases, and the protocol notes.
README_FILE = REPO / "README.md"
CHANGELOG_FILE = REPO / "CHANGELOG.md"
PROTOCOL_NOTES_FILE = REPO / "docs" / "protocol.md"
SLEEP_ESTIMATE_FILE = REPO / "docs" / "sleep-estimate.md"
DOCUMENTS = [README_FILE, CHANGELOG_FILE, PROTOCOL_NOTES_FILE, SLEEP_ESTIMATE_FILE]
README = README_FILE.read_text(encoding="utf-8")


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


MANIFEST = _load_json(INTEGRATION / "manifest.json")
STRINGS = _load_json(INTEGRATION / "strings.json")
ICONS = _load_json(INTEGRATION / "icons.json")
HACS = _load_json(REPO / "hacs.json")
SERVICES = yaml.safe_load((INTEGRATION / "services.yaml").read_text(encoding="utf-8"))

# The entity descriptions of each platform, by key. The base entity uses the
# key as the translation key.
DESCRIPTIONS: dict[str, dict[str, EntityDescription]] = {
    "binary_sensor": {description.key: description for description in BINARY_SENSORS},
    "button": {BUZZ.key: BUZZ},
    "event": {DOUBLE_TAP.key: DOUBLE_TAP},
    "sensor": {description.key: description for description in SENSORS},
}
# (platform, description) of every entity.
ENTITIES = [
    (platform, description)
    for platform, descriptions in DESCRIPTIONS.items()
    for description in descriptions.values()
]
ENTITY_IDS = [f"{platform}-{description.key}" for platform, description in ENTITIES]
ENUM_SENSORS = [
    description
    for description in SENSORS
    if description.device_class is SensorDeviceClass.ENUM
]
# (platform, translation key, translation) of every entity in strings.json.
ENTITY_STRINGS = [
    (platform, key, translation)
    for platform, entities in STRINGS["entity"].items()
    for key, translation in entities.items()
]
# (platform, translation key, icons) of every entity in icons.json.
ENTITY_ICONS = [
    (platform, key, icons)
    for platform, entities in ICONS["entity"].items()
    for key, icons in entities.items()
]

# The selectors of the config flow, by translation key, with their choices.
SELECTORS: dict[str, tuple[SelectSelector, type[Mode | StoredRecords]]] = {
    "mode": (MODE_SELECTOR, Mode),
    "stored_records": (STORED_RECORDS_SELECTOR, StoredRecords),
}

# What hassfest accepts as a translation key or state key is looser (it allows
# hyphens); this integration sticks to lower snake_case.
SNAKE_CASE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
PLACEHOLDER = re.compile(r"\{(\w+)\}")

SOURCE_FILES = sorted(INTEGRATION.rglob("*.py"))
PROTOCOL_FILES = sorted((INTEGRATION / "protocol").glob("*.py"))

# Keys HACS accepts in hacs.json (HACS_MANIFEST_JSON_SCHEMA).
HACS_KEYS = {
    "name",
    "content_in_root",
    "country",
    "filename",
    "hacs",
    "hide_default_branch",
    "homeassistant",
    "persistent_directory",
    "render_readme",
    "zip_release",
}

WORKFLOW_FILES = sorted(path.name for path in WORKFLOWS.glob("*.y*ml"))

# The forms GitHub offers to someone who opens an issue, and their settings.
ISSUE_TEMPLATES = REPO / ".github" / "ISSUE_TEMPLATE"
ISSUE_TEMPLATE_SETTINGS = ISSUE_TEMPLATES / "config.yml"
ISSUE_FORMS = sorted(
    path for path in ISSUE_TEMPLATES.glob("*.yml") if path != ISSUE_TEMPLATE_SETTINGS
)

# Folders that hold nothing of the repository: caches and environments.
UNPUBLISHED_FOLDERS = {
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    "env",
    "htmlcov",
    "venv",
}
TEXT_SUFFIXES = {"", ".json", ".md", ".py", ".toml", ".txt", ".yaml", ".yml"}
# Every text file that is published with the repository.
PUBLISHED_TEXTS = sorted(
    path
    for path in REPO.rglob("*")
    if path.is_file()
    and path.suffix in TEXT_SUFFIXES
    and path.name not in {".coverage", ".DS_Store"}
    and not any(
        part in UNPUBLISHED_FOLDERS or part.startswith(".venv")
        for part in path.relative_to(REPO).parts
    )
)

# Words that have no place in what is published: who or what wrote a text,
# names a maker uses for its devices inside its own software, and words that
# judge instead of describing. They are put together here, so that this file
# does not hold what it looks for. The first group is matched as written, the
# second whatever the case.
UNWANTED_AS_WRITTEN = [r"\bA" + r"I\b", r"\bL" + r"LMs?\b", r"\bG" + r"PT\b"]
UNWANTED_IN_ANY_CASE = [
    "artificial intel" + "ligence",
    "language mod" + "els?",
    "chat" + "bot",
    "chat" + "gpt",
    "cla" + "ude",
    "gem" + "ini",
    "cop" + "ilot",
    "anth" + "ropic",
    "open" + "ai",
    r"\bdev" + r"in\b",
    "generated " + "(?:with|by)",
    "co-auth" + "ored",
    # Not the product this integration is for.
    "(?<!home )(?<!home-)(?<!home_)(?<!home)" + r"\bassis" + "tant",
    "puf" + "fin",
    "mave" + "rick",
    "har" + "vard",
    r"\bgo" + r"ose\b",
    "reverse" + "[ -]?engineer",
    r"\bha" + "ck",
    r"\bcra" + "ck",
    "jail" + "break",
    "expl" + "oit",
    "decomp" + "il",
    "sni" + "ff",
]

# The two environments the tests run in, each with the package that provides
# the Home Assistant test helpers and, through them, the Home Assistant release:
# the current release first, then the oldest supported one.
HELPER_PACKAGES = {
    "requirements_test.txt": "pytest-homeassistant",
    "requirements_test_min.txt": "pytest-homeassistant-custom-component",
}
REQUIREMENTS_FILES = list(HELPER_PACKAGES)
MINIMUM_REQUIREMENTS_FILE = "requirements_test_min.txt"
# The modules of those packages. Only tests/helpers.py may import them.
HELPER_MODULES = {"pytest_homeassistant", "pytest_homeassistant_custom_component"}
HELPERS_FILE = REPO / "tests" / "helpers.py"
TEST_FILES = sorted(set((REPO / "tests").glob("*.py")) - {HELPERS_FILE})


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Bluetooth stack."""


def _relative_id(path: Path) -> str:
    """Return a readable parametrize id for a file of the repository."""
    return path.relative_to(REPO).as_posix()


def _state_translations(platform: str, key: str) -> dict[str, str]:
    """Return the state translations of an entity, or an empty mapping."""
    return STRINGS["entity"].get(platform, {}).get(key, {}).get("state", {})


def _device_class_name(platform: str, device_class: object) -> str | None:
    """Return the name Home Assistant gives an entity of a device class."""
    names = _load_json(HA_COMPONENTS / platform / "strings.json")["entity_component"]
    return names.get(str(device_class), {}).get("name")


def _placeholders(text: str) -> set[str]:
    """Return the names in braces a translation has."""
    return set(PLACEHOLDER.findall(text))


def _load_workflow(name: str) -> dict[str, Any]:
    """Load a GitHub Actions workflow."""
    workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    # YAML 1.1 reads the bare key "on" as the boolean True.
    if True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


def _workflow_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every step of every job of a workflow."""
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def _ci_matrix() -> list[dict[str, str]]:
    """Return the environments the CI workflow runs the tests in."""
    strategy = _load_workflow("ci.yml")["jobs"]["tests"]["strategy"]
    return strategy["matrix"]["include"]


def _tested_release(file: str) -> str:
    """Return the Home Assistant release the CI workflow names for an environment."""
    (entry,) = [entry for entry in _ci_matrix() if entry["requirements"] == file]
    return entry["ha"].split()[0]


def _requirements(file: str) -> dict[str, Requirement]:
    """Return the requirements of a requirements file, by normalized name."""
    requirements: dict[str, Requirement] = {}
    for raw_line in (REPO / file).read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        requirement = Requirement(line)
        name = canonicalize_name(requirement.name)
        assert name not in requirements, f"{name} is listed twice in {file}"
        requirements[name] = requirement
    return requirements


def _pin(requirement: Requirement) -> str | None:
    """Return the version a requirement is pinned to with ``==``, or None."""
    specifiers = list(requirement.specifier)
    if len(specifiers) != 1 or specifiers[0].operator != "==":
        return None
    version = specifiers[0].version
    return None if version.endswith("*") else version


def _installed_version(name: str) -> str | None:
    """Return the installed version of a package, or None."""
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def _environment_file() -> str:
    """Return the requirements file the running environment was installed from."""
    (file,) = [
        file
        for file, package in HELPER_PACKAGES.items()
        if _installed_version(package) is not None
    ]
    return file


def _helper_pins(file: str) -> dict[str, str]:
    """Return the versions the helper package of a requirements file pins.

    These are its own requirements and those of the extras the file asks for.
    Only meaningful for the helper package that is installed.
    """
    helper = _requirements(file)[HELPER_PACKAGES[file]]
    pins: dict[str, str] = {}
    for line in metadata.requires(helper.name) or []:
        requirement = Requirement(line)
        marker = requirement.marker
        wanted = marker is None or any(
            marker.evaluate({"extra": extra}) for extra in ("", *helper.extras)
        )
        if wanted and (version := _pin(requirement)) is not None:
            pins[canonicalize_name(requirement.name)] = version
    return pins


def _environment_pins() -> dict[str, str | None]:
    """Return every version the running environment's requirements file fixes."""
    file = _environment_file()
    own = {name: _pin(requirement) for name, requirement in _requirements(file).items()}
    return {**_helper_pins(file), **own}


def _core_requirements(component: str) -> dict[str, str]:
    """Return the pinned requirements of a Home Assistant core integration."""
    manifest = _load_json(HA_COMPONENTS / component / "manifest.json")
    return {
        canonicalize_name(name): version
        for name, _, version in (
            requirement.partition("==") for requirement in manifest["requirements"]
        )
    }


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _imports(path: Path) -> list[tuple[int, str, list[str]]]:
    """Return (relative level, module, imported names) of every import of a file."""
    imports: list[tuple[int, str, list[str]]] = []
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            imports.extend((0, alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(
                (node.level, node.module or "", [alias.name for alias in node.names])
            )
    return imports


def _called(call: ast.Call) -> str:
    """Return the name of what a call calls: the function or the method."""
    function = call.func
    if isinstance(function, ast.Attribute):
        return function.attr
    return function.id if isinstance(function, ast.Name) else ""


def _calls(node: ast.AST, name: str | None = None) -> list[ast.Call]:
    """Return the calls below a node, of one function or method if it is named."""
    return [
        call
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and (name is None or _called(call) == name)
    ]


def _keyword(call: ast.Call, name: str) -> Any:
    """Return the constant value of a keyword argument, or None."""
    for keyword in call.keywords:
        if keyword.arg == name and isinstance(keyword.value, ast.Constant):
            return keyword.value.value
    return None


def _has_keyword(call: ast.Call, name: str) -> bool:
    return any(keyword.arg == name for keyword in call.keywords)


def _given_placeholders(call: ast.Call) -> set[str]:
    """Return the keys of the ``translation_placeholders`` a call passes."""
    for keyword in call.keywords:
        if keyword.arg == "translation_placeholders":
            assert isinstance(keyword.value, ast.Dict)
            return {ast.literal_eval(key) for key in keyword.value.keys if key}
    return set()


# Every call in the integration's source.
SOURCE_CALLS = [call for path in SOURCE_FILES for call in _calls(_tree(path))]


def _flow(base: str) -> ast.ClassDef:
    """Return the flow class of config_flow.py that derives from ``base``."""
    (flow,) = [
        node
        for node in ast.walk(_tree(INTEGRATION / "config_flow.py"))
        if isinstance(node, ast.ClassDef)
        and any(
            isinstance(parent, ast.Name) and parent.id == base for parent in node.bases
        )
    ]
    return flow


CONFIG_FLOW = _flow("ConfigFlow")
OPTIONS_FLOW = _flow("OptionsFlowWithReload")
# The calls that raise a translated error: they name the translation domain.
ERROR_CALLS = [
    call
    for call in SOURCE_CALLS
    if _has_keyword(call, "translation_domain")
    and _called(call) != "async_create_issue"
]
ISSUE_CALLS = [call for call in SOURCE_CALLS if _called(call) == "async_create_issue"]
SELECTOR_CALLS = [
    call for call in SOURCE_CALLS if _called(call) == "SelectSelectorConfig"
]


def _step_ids(flow: ast.ClassDef) -> set[str]:
    """Return the steps of a flow that show a form."""
    return {_keyword(call, "step_id") for call in _calls(flow, "async_show_form")}


def _field_names(schema: probatio.Schema) -> set[str]:
    """Return the names of the fields of a form."""
    return {str(key.schema) for key in schema.schema}


def _entity_name(platform: str, description: EntityDescription) -> str | None:
    """Return the name Home Assistant shows for an entity."""
    translated = STRINGS["entity"].get(platform, {}).get(description.key, {})
    return translated.get("name") or _device_class_name(
        platform, description.device_class
    )


# --- Markdown ----------------------------------------------------------------

FENCED_BLOCK = re.compile(r"^```.*?^```$", re.MULTILINE | re.DOTALL)
HEADING = re.compile(r"^(#{1,6}) (.+)$", re.MULTILINE)
# The target of a Markdown link or image, and of an HTML attribute that
# names a file or an address.
MARKDOWN_TARGET = re.compile(r"\]\(([^()\s]+)\)")
MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\(([^()\s]+)\)")
HTML_TARGET = re.compile(r'\b(?:src|srcset|href)="([^"]+)"')
HTML_IMAGE = re.compile(r'<(?:img|source)\b[^>]*?\b(?:src|srcset)="([^"]+)"')
EXTERNAL = ("https://", "http://")


def _outside_code(text: str) -> str:
    """Return a Markdown text without its fenced code blocks."""
    return FENCED_BLOCK.sub("", text)


def _headings(text: str) -> list[tuple[int, str]]:
    """Return (level, title) of every heading of a Markdown text."""
    return [
        (len(match.group(1)), match.group(2).strip())
        for match in HEADING.finditer(_outside_code(text))
    ]


def _anchor(heading: str) -> str:
    """Return the anchor GitHub gives a heading.

    Lower case, without punctuation, with a hyphen for every space.
    """
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def _anchors(text: str) -> set[str]:
    """Return the anchors of a Markdown text. A repeated heading is numbered."""
    seen: Counter[str] = Counter()
    anchors = set()
    for _, heading in _headings(text):
        anchor = _anchor(heading)
        anchors.add(f"{anchor}-{seen[anchor]}" if seen[anchor] else anchor)
        seen[anchor] += 1
    return anchors


def _targets(text: str) -> list[str]:
    """Return what the links and images of a Markdown text point at."""
    prose = _outside_code(text)
    return MARKDOWN_TARGET.findall(prose) + HTML_TARGET.findall(prose)


def _images(text: str) -> list[str]:
    """Return the images a Markdown text shows."""
    prose = _outside_code(text)
    return MARKDOWN_IMAGE.findall(prose) + HTML_IMAGE.findall(prose)


def _exists_exactly(folder: Path, relative: str) -> bool:
    """Return whether a path exists below a folder, spelled exactly like this.

    A file system that ignores case would find ``Docs/Images``; the site the
    documentation is read on would not.
    """
    current = folder
    for part in Path(relative).parts:
        if part == "..":
            current = current.parent
            continue
        if not current.is_dir() or part not in {
            entry.name for entry in current.iterdir()
        }:
            return False
        current = current / part
    return True


def _tables(text: str) -> list[list[list[str]]]:
    """Return the tables of a Markdown text: rows of cells, the header first."""
    tables: list[list[list[str]]] = []
    table: list[list[str]] | None = None
    for line in _outside_code(text).splitlines():
        if not line.startswith("|"):
            table = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if table is None:
            table = []
            tables.append(table)
        # The row of dashes below the header is no row.
        if not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            table.append(cells)
    return tables


def _unwanted_words(text: str) -> list[str]:
    """Return what a text says that is not wanted in what is published."""
    # A line break inside a name counts as a space.
    flat = re.sub(r"\s+", " ", text)
    found = [
        match.group(0)
        for pattern in UNWANTED_AS_WRITTEN
        for match in re.finditer(pattern, flat)
    ]
    found.extend(
        match.group(0)
        for pattern in UNWANTED_IN_ANY_CASE
        for match in re.finditer(pattern, flat, re.IGNORECASE)
    )
    return found


def _repository_addresses(text: str) -> list[str]:
    """Return every address on GitHub a text names, in full."""
    return re.findall(r"https://github\.com/[^\s)\"'>\]`]+", text)


def _repository_address_resolves(address: str) -> bool:
    """Return whether an address of this repository leads somewhere.

    The repository itself, its issues, a form for a new issue that exists, a
    heading of the README, and a workflow or its badge.
    """
    repository = MANIFEST["documentation"]
    if not address.startswith(repository):
        return False
    rest = address.removeprefix(repository)
    if rest in ("", "/issues", "/issues/new/choose"):
        return True
    if rest.startswith("#"):
        return rest[1:] in _anchors(README)
    if form := re.fullmatch(r"/issues/new\?template=([\w.-]+)", rest):
        return ISSUE_TEMPLATES / form.group(1) in ISSUE_FORMS
    if workflow := re.fullmatch(r"/actions/workflows/([\w.-]+?)(?:/badge\.svg)?", rest):
        return workflow.group(1) in WORKFLOW_FILES
    return False


def _section(text: str, heading: str) -> str:
    """Return the text of a Markdown section, without its heading."""
    return text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


def _bullets_after(text: str, lead: str) -> list[str]:
    """Return the items of the list that follows a line in bold, each on one line."""
    block = text.split(f"\n**{lead}**\n", 1)[1].lstrip("\n").split("\n\n", 1)[0]
    assert block.startswith("- ")
    return [re.sub(r"\s+", " ", item) for item in block[2:].split("\n- ")]


def _returned_keys(path: Path, function: str) -> list[str]:
    """Return the keys of the dictionary a function or method returns."""
    (definition,) = [
        node
        for node in ast.walk(_tree(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == function
    ]
    (returned,) = [
        node.value for node in ast.walk(definition) if isinstance(node, ast.Return)
    ]
    # The dictionary itself, or the first one in what is returned: the
    # outermost, where it is handed to a function on the way out.
    dictionary = next(node for node in ast.walk(returned) if isinstance(node, ast.Dict))
    return [ast.literal_eval(key) for key in dictionary.keys if key]


def _yaml_blocks(text: str) -> list[Any]:
    """Return the parsed YAML examples of a Markdown text."""
    blocks = re.findall(r"^```yaml\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)
    return [yaml.safe_load(block) for block in blocks]


def _mappings(node: Any) -> list[dict[str, Any]]:
    """Return every mapping below a parsed YAML node."""
    if isinstance(node, dict):
        return [node, *(found for value in node.values() for found in _mappings(value))]
    if isinstance(node, list):
        return [found for item in node for found in _mappings(item)]
    return []


# How the entity tables of the README call a platform.
README_PLATFORMS = {
    "Sensor": "sensor",
    "Binary sensor": "binary_sensor",
    "Event": "event",
    "Button": "button",
}
# (name, platform, unit, notes) of every row of those tables.
README_ENTITIES = [
    (
        row[0],
        README_PLATFORMS[row[1].partition(", ")[0]],
        row[1].partition(", ")[2],
        row[2],
    )
    for table in _tables(README)
    if table[0] == ["Entity", "Type", "Notes"]
    for row in table[1:]
]


# --- Translations ------------------------------------------------------------


def test_strings_match_english_translation() -> None:
    assert _load_json(INTEGRATION / "translations" / "en.json") == STRINGS


def test_strings_sections() -> None:
    assert set(STRINGS) == {
        "config",
        "options",
        "selector",
        "entity",
        "issues",
        "exceptions",
        "services",
    }


def test_entity_translation_key_is_its_key() -> None:
    """The base entity sets the translation key of every entity to its key."""
    assignments = [
        node
        for node in ast.walk(_tree(INTEGRATION / "entity.py"))
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute) and target.attr == "_attr_translation_key"
            for target in node.targets
        )
    ]
    assert len(assignments) == 1
    assert isinstance(assignments[0].value, ast.Name)
    assert assignments[0].value.id == "key"
    # No description names a translation key of its own.
    assert not [
        description.key for _, description in ENTITIES if description.translation_key
    ]


def test_entity_platforms() -> None:
    """Every platform the integration sets up has its entities checked here."""
    assert sorted(DESCRIPTIONS) == sorted(platform.value for platform in PLATFORMS)
    assert all(DESCRIPTIONS.values())
    for descriptions in DESCRIPTIONS.values():
        assert all(key == description.key for key, description in descriptions.items())
    # No two descriptions of a platform share a key.
    assert len(DESCRIPTIONS["sensor"]) == len(SENSORS)
    assert len(DESCRIPTIONS["binary_sensor"]) == len(BINARY_SENSORS)


@pytest.mark.parametrize(("platform", "description"), ENTITIES, ids=ENTITY_IDS)
def test_entity_has_a_name(platform: str, description: EntityDescription) -> None:
    """An entity is named by its translation, or else by its device class."""
    assert SNAKE_CASE.fullmatch(description.key)
    translation = STRINGS["entity"].get(platform, {}).get(description.key)
    if translation is not None:
        assert translation["name"]
        return
    assert description.device_class is not None
    assert description.device_class != SensorDeviceClass.ENUM
    name = _device_class_name(platform, description.device_class)
    assert name
    # A name of its own, not the name of the platform.
    assert not name.startswith("[%key:")


def test_entities_named_by_their_device_class() -> None:
    unnamed = {
        f"{platform}.{description.key}": _device_class_name(
            platform, description.device_class
        )
        for platform, description in ENTITIES
        if description.key not in STRINGS["entity"].get(platform, {})
    }
    assert unnamed == {
        "binary_sensor.charging": "Charging",
        "binary_sensor.connected": "Connectivity",
        "sensor.battery": "Battery",
        "sensor.rssi": "Signal strength",
    }


@pytest.mark.parametrize(
    ("platform", "key"),
    [(platform, key) for platform, key, _ in ENTITY_STRINGS],
)
def test_translated_entity_is_described(platform: str, key: str) -> None:
    """Every entity in strings.json belongs to an entity description."""
    assert SNAKE_CASE.fullmatch(key)
    assert key in DESCRIPTIONS[platform]


@pytest.mark.parametrize("platform", sorted(DESCRIPTIONS))
def test_entity_names_differ_within_a_platform(platform: str) -> None:
    names = [
        STRINGS["entity"].get(platform, {}).get(description.key, {}).get("name")
        or _device_class_name(platform, description.device_class)
        for description in DESCRIPTIONS[platform].values()
    ]
    assert len(set(names)) == len(names)


@pytest.mark.parametrize(
    "description", ENUM_SENSORS, ids=lambda description: description.key
)
def test_enum_options_match_state_translations(description: EntityDescription) -> None:
    """Each option of an ENUM sensor has a state translation and vice versa."""
    assert description.options
    assert len(set(description.options)) == len(description.options)
    states = _state_translations("sensor", description.key)
    assert set(states) == set(description.options)
    assert all(states.values())
    assert not [key for key in states if not SNAKE_CASE.fullmatch(key)]


def test_binary_sensors() -> None:
    """What each binary sensor is, and that only a standalone strap has more
    than the connection."""
    assert {
        description.key: (description.device_class, description.entity_category)
        for description in BINARY_SENSORS
    } == {
        "connected": (BinarySensorDeviceClass.CONNECTIVITY, EntityCategory.DIAGNOSTIC),
        "worn": (None, None),
        "powerpack_attached": (BinarySensorDeviceClass.PLUG, EntityCategory.DIAGNOSTIC),
        "charging": (
            BinarySensorDeviceClass.BATTERY_CHARGING,
            EntityCategory.DIAGNOSTIC,
        ),
    }
    assert STRINGS["entity"]["binary_sensor"] == {
        "worn": {"name": "On wrist"},
        "powerpack_attached": {"name": "PowerPack attached"},
    }
    setups = {
        "broadcast": SimpleNamespace(kind=DeviceKind.STRAP, standalone=False),
        "standalone": SimpleNamespace(kind=DeviceKind.STRAP, standalone=True),
        "powerpack": SimpleNamespace(kind=DeviceKind.POWERPACK, standalone=False),
    }
    assert {
        setup: [
            description.key
            for description in BINARY_SENSORS
            if description.exists_fn(coordinator)
        ]
        for setup, coordinator in setups.items()
    } == {
        "broadcast": ["connected"],
        "standalone": ["connected", "worn", "powerpack_attached", "charging"],
        "powerpack": [],
    }


def test_enum_sensors() -> None:
    assert {description.key: description.options for description in ENUM_SENSORS} == {
        "activity": ["still", "walk", "run"],
        "rest_state": ["wake", "still", "sleep", "up"],
        "sleep_stage": ["awake", "light", "deep", "rem"],
    }


@pytest.mark.parametrize(
    ("platform", "key"),
    [
        (platform, key)
        for platform, key, translation in ENTITY_STRINGS
        if "state" in translation
    ],
)
def test_state_translations_belong_to_enum_sensor(platform: str, key: str) -> None:
    assert platform == "sensor"
    assert key in {description.key for description in ENUM_SENSORS}


def test_event_types_are_translated() -> None:
    translation = STRINGS["entity"]["event"][DOUBLE_TAP.key]
    states = translation["state_attributes"]["event_type"]["state"]
    assert set(states) == set(DOUBLE_TAP.event_types) == {"double_tap"}
    assert all(states.values())


# --- Icons -------------------------------------------------------------------


def test_icons_sections() -> None:
    assert set(ICONS) == {"entity", "services"}


@pytest.mark.parametrize(
    ("platform", "key"), [(platform, key) for platform, key, _ in ENTITY_ICONS]
)
def test_icon_entity_is_known(platform: str, key: str) -> None:
    """Every entity in icons.json is an entity of the integration."""
    assert platform in DESCRIPTIONS
    assert key in DESCRIPTIONS[platform]


@pytest.mark.parametrize(
    ("platform", "key", "icons"),
    ENTITY_ICONS,
    ids=[f"{platform}-{key}" for platform, key, _ in ENTITY_ICONS],
)
def test_icons_are_material_design_icons(
    platform: str, key: str, icons: dict[str, Any]
) -> None:
    """Every icon is an mdi: icon, and state icons differ from the default."""
    assert set(icons) <= {"default", "state"}
    default = icons["default"]
    assert default.startswith("mdi:")
    state_icons: dict[str, str] = icons.get("state", {})
    assert all(icon.startswith("mdi:") for icon in state_icons.values())
    # hassfest rejects a state icon that merely repeats the default.
    assert default not in state_icons.values()


@pytest.mark.parametrize(
    ("platform", "key", "icons"),
    [entry for entry in ENTITY_ICONS if "state" in entry[2]],
    ids=[
        f"{platform}-{key}" for platform, key, icons in ENTITY_ICONS if "state" in icons
    ],
)
def test_state_icons_are_for_states_the_entity_has(
    platform: str, key: str, icons: dict[str, Any]
) -> None:
    if platform == "binary_sensor":
        assert set(icons["state"]) <= {"on", "off"}
    else:
        assert platform == "sensor"
        assert set(icons["state"]) <= set(DESCRIPTIONS[platform][key].options or ())


def test_service_icons() -> None:
    assert set(ICONS["services"]) == set(SERVICES) == {SERVICE_BUZZ}
    for icons in ICONS["services"].values():
        assert set(icons) == {"service"}
        assert icons["service"].startswith("mdi:")


# --- Selectors, errors and repair issues -------------------------------------


@pytest.mark.parametrize("key", sorted(SELECTORS))
def test_selector_options_are_translated(key: str) -> None:
    selector, choices = SELECTORS[key]
    assert selector.config["translation_key"] == key
    options = selector.config["options"]
    assert options == [choice.value for choice in choices]
    translations = STRINGS["selector"][key]["options"]
    assert set(translations) == set(options)
    assert all(translations.values())
    assert not [option for option in options if not SNAKE_CASE.fullmatch(option)]


def test_selector_choices() -> None:
    assert [mode.value for mode in Mode] == ["broadcast", "standalone"]
    assert [choice.value for choice in StoredRecords] == ["keep", "read_and_clear"]


def test_every_selector_in_the_code_is_translated() -> None:
    assert len(SELECTOR_CALLS) == 2
    assert all(
        isinstance(_keyword(call, "translation_key"), str) for call in SELECTOR_CALLS
    )
    used = {_keyword(call, "translation_key") for call in SELECTOR_CALLS}
    assert used == set(STRINGS["selector"]) == set(SELECTORS)


def test_translation_keys_in_the_code_are_literal() -> None:
    """Every translation key is written out, so that it can be checked here."""
    keyed = [call for call in SOURCE_CALLS if _has_keyword(call, "translation_key")]
    assert len(keyed) == len(ERROR_CALLS) + len(ISSUE_CALLS) + len(SELECTOR_CALLS)
    # Each of them is an error, a repair issue or a selector.
    assert not [
        ast.unparse(call.func)
        for call in keyed
        if not any(
            call is known for known in (*ERROR_CALLS, *ISSUE_CALLS, *SELECTOR_CALLS)
        )
    ]
    assert all(isinstance(_keyword(call, "translation_key"), str) for call in keyed)


def test_errors_are_translated() -> None:
    """Every error the integration raises is translated, and no other."""
    assert ERROR_CALLS
    assert {_called(call) for call in ERROR_CALLS} == {
        "HomeAssistantError",
        "ServiceValidationError",
    }
    used = {_keyword(call, "translation_key") for call in ERROR_CALLS}
    assert used == set(STRINGS["exceptions"])
    assert not [key for key in used if not SNAKE_CASE.fullmatch(key)]
    assert all(
        _keyword(call, "translation_domain") is None
        and ast.unparse(
            next(
                keyword.value
                for keyword in call.keywords
                if keyword.arg == "translation_domain"
            )
        )
        == "DOMAIN"
        for call in ERROR_CALLS
    )


@pytest.mark.parametrize(
    "call", ERROR_CALLS, ids=lambda call: _keyword(call, "translation_key")
)
def test_error_message_gets_its_placeholders(call: ast.Call) -> None:
    message = STRINGS["exceptions"][_keyword(call, "translation_key")]["message"]
    assert message
    assert _placeholders(message) == _given_placeholders(call)


def test_repair_issues_are_translated() -> None:
    assert ISSUE_CALLS
    used = {_keyword(call, "translation_key") for call in ISSUE_CALLS}
    assert used == set(STRINGS["issues"])
    for call in ISSUE_CALLS:
        issue = STRINGS["issues"][_keyword(call, "translation_key")]
        assert set(issue) == {"title", "description"}
        assert issue["title"]
        assert issue["description"]
        given = _given_placeholders(call)
        assert _placeholders(issue["title"]) <= given
        assert _placeholders(issue["description"]) <= given
        assert given == _placeholders(issue["title"]) | _placeholders(
            issue["description"]
        )


# --- Config flow -------------------------------------------------------------


def _abort_reasons(flow: ast.ClassDef) -> set[str]:
    """Return every reason a flow can abort with.

    Besides the explicit ``async_abort`` calls, two helpers abort on their own:
    ``_abort_if_unique_id_configured`` and, unless it is told not to,
    ``async_set_unique_id``.
    """
    reasons = {_keyword(call, "reason") for call in _calls(flow, "async_abort")}
    if _calls(flow, "_abort_if_unique_id_configured"):
        reasons.add("already_configured")
    if any(
        _keyword(call, "raise_on_progress") is not False
        for call in _calls(flow, "async_set_unique_id")
    ):
        reasons.add("already_in_progress")
    return reasons


@pytest.mark.parametrize(
    ("flow", "section", "reasons"),
    [
        (
            CONFIG_FLOW,
            "config",
            {
                "already_configured",
                "already_in_progress",
                "no_devices_found",
                "not_supported",
            },
        ),
        # A PowerPack has nothing to choose.
        (OPTIONS_FLOW, "options", {"no_options"}),
    ],
    ids=["config", "options"],
)
def test_abort_reasons_match_translations(
    flow: ast.ClassDef, section: str, reasons: set[str]
) -> None:
    aborts = _calls(flow, "async_abort")
    assert aborts
    assert all(isinstance(_keyword(call, "reason"), str) for call in aborts)
    assert _abort_reasons(flow) == set(STRINGS[section]["abort"]) == reasons
    assert all(STRINGS[section]["abort"].values())
    assert not [
        reason
        for reason in STRINGS[section]["abort"]
        if not SNAKE_CASE.fullmatch(reason)
    ]


def test_options_flow_aborts_before_it_shows_a_form() -> None:
    """The one abort of the options flow is the first thing its first step does."""
    (abort,) = _calls(OPTIONS_FLOW, "async_abort")
    assert _keyword(abort, "reason") == "no_options"
    (init,) = [
        node
        for node in ast.walk(OPTIONS_FLOW)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_step_init"
    ]
    statements = [node for node in init.body if not isinstance(node, ast.Expr)]
    assert isinstance(statements[0], ast.If)
    assert _calls(statements[0], "async_abort") == [abort]
    assert not _calls(statements[0], "async_show_form")


def test_options_flow_words_its_fields_as_the_config_flow_does() -> None:
    """The same question has the same label and explanation in both flows."""
    for config_step, options_step in (("strap", "init"), ("standalone", "standalone")):
        config = STRINGS["config"]["step"][config_step]
        options = STRINGS["options"]["step"][options_step]
        assert options["data"] == config["data"]
        assert options["data_description"] == config["data_description"]


@pytest.mark.parametrize(
    ("flow", "section"),
    [(CONFIG_FLOW, "config"), (OPTIONS_FLOW, "options")],
    ids=["config", "options"],
)
def test_form_steps_match_translations(flow: ast.ClassDef, section: str) -> None:
    """The steps that show a form are exactly those in strings.json."""
    step_ids = _step_ids(flow)
    assert None not in step_ids
    assert step_ids == set(STRINGS[section]["step"])
    methods = {
        node.name for node in ast.walk(flow) if isinstance(node, ast.AsyncFunctionDef)
    }
    assert {f"async_step_{step_id}" for step_id in step_ids} <= methods
    assert not _calls(flow, "async_show_menu")
    assert not _calls(flow, "async_show_progress")


@pytest.mark.parametrize(
    ("section", "step", "fields"),
    [
        ("config", "user", {CONF_ADDRESS}),
        ("config", "strap", _field_names(_mode_schema(DEFAULT_MODE))),
        ("config", "standalone", _field_names(_standalone_schema(None, True))),
        ("config", "broadcast_only", set()),
        ("config", "powerpack", set()),
        ("options", "init", _field_names(_mode_schema(DEFAULT_MODE))),
        ("options", "broadcast_only", set()),
        ("options", "standalone", _field_names(_standalone_schema(None, True))),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_step_fields_are_translated(section: str, step: str, fields: set[str]) -> None:
    """Every field of a form has a label, and no label is left without a field."""
    translation = STRINGS[section]["step"][step]
    assert set(translation.get("data", {})) == fields
    assert all(translation.get("data", {}).values())
    assert set(translation.get("data_description", {})) <= fields
    assert all(translation.get("data_description", {}).values())


def test_fields_of_the_forms() -> None:
    assert _field_names(_mode_schema(DEFAULT_MODE)) == {CONF_MODE}
    assert _field_names(_standalone_schema(None, True)) == {
        CONF_STORED_RECORDS,
        CONF_LIVE_HEART_RATE,
    }


def test_step_descriptions_get_their_placeholders() -> None:
    """A description only names what the flow passes to it."""
    (function,) = [
        node
        for node in ast.walk(CONFIG_FLOW)
        if isinstance(node, ast.FunctionDef) and node.name == "_placeholders"
    ]
    (returned,) = [
        node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)
    ]
    given = {ast.literal_eval(key) for key in returned.keys if key}
    assert given == {"name", "address", "rssi", "scanner"}
    with_placeholders = {
        _keyword(call, "step_id")
        for call in _calls(CONFIG_FLOW, "async_show_form")
        if _has_keyword(call, "description_placeholders")
    }
    assert with_placeholders == {
        "strap",
        "broadcast_only",
        "standalone",
        "powerpack",
    }
    for step, translation in STRINGS["config"]["step"].items():
        used = _placeholders(translation.get("description", ""))
        assert used <= (given if step in with_placeholders else set()), step
    for translation in STRINGS["options"]["step"].values():
        assert not _placeholders(translation.get("description", ""))
    assert _placeholders(STRINGS["config"]["flow_title"]) == {"name"}


# --- The buzz action ---------------------------------------------------------


def test_services_file_describes_the_registered_action() -> None:
    assert set(SERVICES) == {SERVICE_BUZZ} == {"buzz"}
    registered = [
        call
        for call in _calls(_tree(INTEGRATION / "__init__.py"), "async_register")
        if isinstance(call.func, ast.Attribute)
    ]
    assert len(registered) == 1
    assert [ast.unparse(argument) for argument in registered[0].args[:2]] == [
        "DOMAIN",
        "SERVICE_BUZZ",
    ]
    assert ast.unparse(
        next(
            keyword.value
            for keyword in registered[0].keywords
            if keyword.arg == "schema"
        )
    ) == ("BUZZ_SCHEMA")


def test_services_file_matches_the_schema() -> None:
    fields = SERVICES[SERVICE_BUZZ]["fields"]
    keys = {str(key.schema): key for key in BUZZ_SCHEMA.schema}
    assert set(fields) == set(keys) == {ATTR_DEVICE_ID, ATTR_PULSES}
    # What the schema requires is marked as required, and nothing else.
    assert {name for name, field in fields.items() if field.get("required")} == {
        name for name, key in keys.items() if isinstance(key, probatio.Required)
    }
    assert isinstance(keys[ATTR_DEVICE_ID], probatio.Required)
    assert isinstance(keys[ATTR_PULSES], probatio.Optional)
    assert fields[ATTR_DEVICE_ID]["selector"] == {"device": {"integration": DOMAIN}}
    assert fields[ATTR_PULSES]["selector"] == {
        "number": {"min": 1, "max": MAX_BUZZ_PULSES, "mode": "slider"}
    }
    assert MAX_BUZZ_PULSES == 8
    # The default of the form is the default of the schema.
    assert fields[ATTR_PULSES]["default"] == DEFAULT_BUZZ_PULSES == 2
    assert BUZZ_SCHEMA({ATTR_DEVICE_ID: "abc"}) == {
        ATTR_DEVICE_ID: "abc",
        ATTR_PULSES: 2,
    }


@pytest.mark.parametrize("pulses", range(1, 9))
def test_buzz_schema_accepts_what_the_form_offers(pulses: int) -> None:
    assert BUZZ_SCHEMA({ATTR_DEVICE_ID: "abc", ATTR_PULSES: pulses}) == {
        ATTR_DEVICE_ID: "abc",
        ATTR_PULSES: pulses,
    }
    # A template renders a number as text.
    assert BUZZ_SCHEMA({ATTR_DEVICE_ID: "abc", ATTR_PULSES: str(pulses)}) == {
        ATTR_DEVICE_ID: "abc",
        ATTR_PULSES: pulses,
    }


@pytest.mark.parametrize(
    "data",
    [
        {ATTR_DEVICE_ID: "abc", ATTR_PULSES: 0},
        {ATTR_DEVICE_ID: "abc", ATTR_PULSES: 9},
        {ATTR_DEVICE_ID: "abc", ATTR_PULSES: -1},
        {ATTR_DEVICE_ID: "abc", ATTR_PULSES: 1000},
        {ATTR_DEVICE_ID: "abc", ATTR_PULSES: "many"},
        {ATTR_DEVICE_ID: "abc", ATTR_PULSES: None},
        {ATTR_PULSES: 2},
        {},
        {ATTR_DEVICE_ID: "abc", ATTR_PULSES: 2, "strength": 3},
    ],
)
def test_buzz_schema_rejects_what_the_form_does_not_offer(data: dict[str, Any]) -> None:
    with pytest.raises(probatio.Invalid):
        BUZZ_SCHEMA(data)


def test_buzz_action_is_translated() -> None:
    assert set(STRINGS["services"]) == set(SERVICES)
    translation = STRINGS["services"][SERVICE_BUZZ]
    assert translation["name"]
    assert translation["description"]
    assert set(translation["fields"]) == set(SERVICES[SERVICE_BUZZ]["fields"])
    for field in translation["fields"].values():
        assert set(field) == {"name", "description"}
        assert field["name"]
        assert field["description"]


# --- manifest.json -----------------------------------------------------------


def test_manifest_identity() -> None:
    assert MANIFEST["domain"] == DOMAIN == "whoop_ble"
    assert MANIFEST["domain"] == INTEGRATION.name
    assert MANIFEST["name"] == "WHOOP BLE"
    assert MANIFEST["codeowners"]
    assert all(owner.startswith("@") for owner in MANIFEST["codeowners"])


def test_manifest_version_is_semver() -> None:
    """The manifest has a version, which custom integrations need to load."""
    version = AwesomeVersion(
        MANIFEST["version"], ensure_strategy=AwesomeVersionStrategy.SEMVER
    )
    assert version.strategy is AwesomeVersionStrategy.SEMVER
    assert re.fullmatch(r"\d+\.\d+\.\d+", MANIFEST["version"])


def test_manifest_links() -> None:
    """The documentation and issue tracker links point at one GitHub repository."""
    repository = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+")
    documentation = repository.match(MANIFEST["documentation"])
    issue_tracker = repository.match(MANIFEST["issue_tracker"])
    assert documentation is not None
    assert issue_tracker is not None
    assert documentation.group() == issue_tracker.group()
    assert documentation.group() == MANIFEST["documentation"]
    assert documentation.group().endswith("/ha-whoop-ble")
    # HACS wants the tracker of the repository the integration is installed from.
    assert MANIFEST["issue_tracker"] == f"{issue_tracker.group()}/issues"
    # The owner of the repository is the code owner.
    owner = documentation.group().split("/")[3]
    assert f"@{owner}" in MANIFEST["codeowners"]


def test_manifest_describes_a_local_device() -> None:
    assert MANIFEST["config_flow"] is True
    assert MANIFEST["integration_type"] == "device"
    # The strap pushes its measurements over a connection; nothing is polled
    # through a cloud.
    assert MANIFEST["iot_class"] == "local_push"
    assert MANIFEST["dependencies"] == ["bluetooth_adapters"]
    # The loader forces "custom"; hassfest rejects the key for custom integrations.
    assert "quality_scale" not in MANIFEST


def test_manifest_requirements() -> None:
    assert MANIFEST["requirements"] == ["bleak-retry-connector>=3.5.0"]
    (requirement,) = [Requirement(line) for line in MANIFEST["requirements"]]
    installed = _installed_version(requirement.name)
    assert installed is not None
    assert requirement.specifier.contains(installed)
    # Home Assistant's own Bluetooth integration needs a release that fits too.
    assert requirement.specifier.contains(
        _core_requirements("bluetooth")["bleak-retry-connector"]
    )


def test_manifest_bluetooth_matchers() -> None:
    """A strap generation and the PowerPack by service, a strap by its name."""
    assert MANIFEST["bluetooth"] == [
        {"connectable": True, "service_uuid": "fd4b0001-cce1-4033-93ce-002d5875f58a"},
        {"connectable": True, "service_uuid": "61080001-8d6d-82b8-614a-1c8cb0f8dcc6"},
        {"connectable": True, "service_uuid": "11500001-6215-11ee-8c99-0242ac120002"},
        {"connectable": True, "local_name": "WHOOP*"},
    ]


def test_manifest_matchers_follow_the_protocol() -> None:
    matchers = MANIFEST["bluetooth"]
    # The devices are connected to: a matcher for advertisements that cannot
    # be connected to would find devices the integration cannot use.
    assert all(matcher["connectable"] is True for matcher in matchers)
    services = [
        matcher["service_uuid"] for matcher in matchers if "service_uuid" in matcher
    ]
    assert sorted(services) == sorted(
        [UUID_GEN5_SERVICE, UUID_GEN4_SERVICE, UUID_POWERPACK_SERVICE]
    )
    # The Bluetooth integration compares lower-case UUIDs.
    assert all(service == service.lower() for service in services)
    names = [matcher["local_name"] for matcher in matchers if "local_name" in matcher]
    assert names == [f"{STRAP_NAME_PREFIX}*"]
    # Home Assistant indexes name matchers by their first characters.
    assert len(names[0].split("*")[0]) >= LOCAL_NAME_MIN_MATCH_LENGTH
    assert all(set(matcher) - {"connectable"} for matcher in matchers)


@pytest.mark.parametrize(
    ("role", "name", "service", "matching"),
    [
        # The PowerPack: by its service.
        (
            "powerpack",
            "WBB5CP0000001",
            "11500001-6215-11ee-8c99-0242ac120002",
            [False, False, True, False],
        ),
        # The strap: by its service and by its name.
        (
            "strap_unpaired",
            "WHOOP 5C00000001",
            "fd4b0001-cce1-4033-93ce-002d5875f58a",
            [True, False, False, True],
        ),
        # The strap while it only offers the heart rate service: by its name.
        (
            "strap_heart_rate_broadcast",
            "WHOOP 5C00000001",
            "0000180d-0000-1000-8000-00805f9b34fb",
            [False, False, False, True],
        ),
    ],
    ids=["powerpack", "strap_unpaired", "strap_heart_rate_broadcast"],
)
def test_real_advertisement_matches_the_manifest(
    role: str, name: str, service: str, matching: list[bool]
) -> None:
    """Home Assistant's own matching finds each captured advertisement."""
    (advertisement,) = [
        advertisement
        for advertisement in load_fixture("whoop5_esp32_advertisements.json")[
            "esp32_proxy_advertisements"
        ]
        if advertisement["role"] == role
    ]
    raw = bytes.fromhex(advertisement["raw_hex"])
    # The name and the service are in the data: the service least significant
    # byte first, a standard one as its 16 bits.
    assert name.encode() in raw
    service_bytes = bytes.fromhex(service.replace("-", ""))[::-1]
    assert service_bytes in raw or service_bytes[12:14] in raw
    info = make_service_info(
        address=advertisement["address"], name=name, service_uuids=[service]
    )
    assert [
        ble_device_matches(matcher, info) for matcher in MANIFEST["bluetooth"]
    ] == matching


def test_other_heart_rate_monitor_does_not_match_the_manifest() -> None:
    info = make_service_info(
        name="Chest strap", service_uuids=["0000180d-0000-1000-8000-00805f9b34fb"]
    )
    assert not any(
        ble_device_matches(matcher, info) for matcher in MANIFEST["bluetooth"]
    )


def test_manifest_key_order() -> None:
    """Manifest keys are sorted the way hassfest wants: domain, name, the rest."""
    keys = list(MANIFEST)
    assert keys == ["domain", "name", *sorted(set(keys) - {"domain", "name"})]


# --- HACS and repository layout ----------------------------------------------


def test_hacs_manifest() -> None:
    """hacs.json only uses keys HACS knows and names the integration."""
    assert set(HACS) <= HACS_KEYS
    assert HACS["name"] == MANIFEST["name"]
    # Deprecated: HACS always renders the README.
    assert "render_readme" not in HACS
    # A zip release needs a file name.
    assert "filename" in HACS or not HACS.get("zip_release")


def test_hacs_minimum_home_assistant_version() -> None:
    """The minimum Home Assistant version is one the tests actually cover."""
    minimum = AwesomeVersion(HACS["homeassistant"])
    assert minimum <= AwesomeVersion(HA_VERSION)
    # The oldest release the tests run on belongs to the series that is
    # declared as the minimum: same year, same month.
    oldest = AwesomeVersion(_tested_release(MINIMUM_REQUIREMENTS_FILE))
    assert oldest >= minimum
    assert (oldest.section(0), oldest.section(1)) == (
        minimum.section(0),
        minimum.section(1),
    )


def test_single_integration_directory() -> None:
    """HACS requires exactly one integration directory in custom_components."""
    directories = [
        path.name
        for path in (REPO / "custom_components").iterdir()
        if path.is_dir() and path.name != "__pycache__"
    ]
    assert directories == [DOMAIN]


def test_integration_files() -> None:
    """The files Home Assistant and hassfest look for are there."""
    for name in (
        "__init__.py",
        "config_flow.py",
        "diagnostics.py",
        "icons.json",
        "manifest.json",
        "services.yaml",
        "strings.json",
        "translations/en.json",
        *(f"{platform.value}.py" for platform in PLATFORMS),
    ):
        assert (INTEGRATION / name).is_file(), name


def test_license_is_mit() -> None:
    text = (REPO / "LICENSE").read_text(encoding="utf-8")
    assert text.startswith("MIT License\n")
    assert "Copyright (c) 2026 Ciarán Trevino" in text


@pytest.mark.parametrize(
    "pattern",
    [
        "__pycache__/",
        ".venv/",
        ".pytest_cache/",
        ".ruff_cache/",
        ".coverage",
        "htmlcov/",
        ".DS_Store",
        ".idea/",
        ".vscode/",
        # Raw captures and local notes carry the addresses of real devices.
        "captures/",
        "*.jsonl",
        "*.pcap",
        "*.pcapng",
        "*.pklg",
        ".local-*",
    ],
)
def test_gitignore_covers_local_files(pattern: str) -> None:
    """Caches, environments, editor files and captures are never committed."""
    patterns = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert pattern in patterns


def test_gitignore_keeps_the_fixtures() -> None:
    """No pattern hides a file the tests need."""
    patterns = [
        line.strip()
        for line in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert not [pattern for pattern in patterns if pattern.startswith("!")]
    assert "*.json" not in patterns
    assert "fixtures/" not in patterns
    assert "tests/" not in patterns


def test_fixture_files() -> None:
    """Fifteen sanitized files, each of them JSON that a test reads."""
    names = sorted(path.name for path in FIXTURES.iterdir())
    assert names == [
        "whoop5_app_session.json",
        "whoop5_app_session_excerpt.json",
        "whoop5_beat_intervals.json",
        "whoop5_coexistence_0x180d.json",
        "whoop5_esp32_advertisements.json",
        "whoop5_evening_actions.json",
        "whoop5_first_session.json",
        "whoop5_heart_rate_intervals.json",
        "whoop5_night.json",
        "whoop5_night_2.json",
        "whoop5_night_3.json",
        "whoop5_night_4.json",
        "whoop5_night_records.json",
        "whoop5_powerpack_gatt.json",
        "whoop5_workout.json",
    ]
    assert "fifteen sanitized files from twelve recordings" in " ".join(README.split())
    # These two modules list every fixture by name; the others name the ones
    # they load.
    listing = {Path(__file__).name, "test_repository_hygiene.py"}
    sources = [
        path.read_text(encoding="utf-8")
        for path in sorted((REPO / "tests").glob("*.py"))
        if path.name not in listing
    ]
    for name in names:
        assert json.loads((FIXTURES / name).read_text(encoding="utf-8")), name
        assert any(f'"{name}"' in source for source in sources), name


# --- Documentation -----------------------------------------------------------


def test_documentation_files() -> None:
    for path in DOCUMENTS:
        assert path.is_file(), _relative_id(path)
        text = path.read_text(encoding="utf-8")
        # One title, and it comes first.
        assert [level for level, _ in _headings(text)].count(1) == 1
        assert text.startswith("# ")
        assert text.endswith("\n")


@pytest.mark.parametrize("path", DOCUMENTS, ids=_relative_id)
def test_document_links_resolve(path: Path) -> None:
    """Every relative link leads to a file, every anchor to a heading."""
    text = path.read_text(encoding="utf-8")
    anchors = _anchors(text)
    for target in _targets(text):
        if target.startswith(EXTERNAL):
            continue
        # Nothing but web addresses, files of the repository and anchors.
        assert ":" not in target, target
        file, _, fragment = target.partition("#")
        if not file:
            assert fragment in anchors, target
            continue
        assert not file.startswith("/"), target
        linked = (path.parent / file).resolve()
        assert REPO.resolve() in linked.parents, target
        assert _exists_exactly(path.parent, file), target
        if fragment:
            assert fragment in _anchors(linked.read_text(encoding="utf-8")), target


def test_readme_links_within_the_page_and_to_files() -> None:
    """The README has links of both kinds for the test above to check."""
    local = [target for target in _targets(README) if not target.startswith(EXTERNAL)]
    assert len([target for target in local if target.startswith("#")]) >= 17
    files = {target for target in local if not target.startswith("#")}
    assert {"LICENSE", "docs/protocol.md"} <= files


def test_readme_contents_list_names_every_section() -> None:
    sections = [heading for level, heading in _headings(README) if level == 2]
    assert sections[0] == "Contents"
    contents = README.split("\n## Contents\n", 1)[1].split("\n## ", 1)[0]
    listed = re.findall(r"^- \[([^\]]+)\]\(#([^)]+)\)$", contents, re.MULTILINE)
    assert [title for title, _ in listed] == sections[1:]
    assert [anchor for _, anchor in listed] == [
        _anchor(heading) for heading in sections[1:]
    ]
    # No two headings share an anchor, so every link is unambiguous.
    assert len(_anchors(README)) == len(_headings(README))


def test_anchor_of_a_heading() -> None:
    assert _anchor("How well is it tested?") == "how-well-is-it-tested"
    assert _anchor("Strap, both modes") == "strap-both-modes"
    assert _anchor("Is it yours?") == "is-it-yours"
    assert _anchors("# A\n\n## B b\n\n```text\n# no heading\n```\n\n## B b\n") == {
        "a",
        "b-b",
        "b-b-1",
    }


def test_readme_images_exist() -> None:
    """Every image the README shows is in the repository, and none is left over."""
    images = _images(README)
    local = sorted({image for image in images if not image.startswith(EXTERNAL)})
    assert local
    for image in local:
        assert _exists_exactly(REPO, image), image
        assert image.endswith(".png"), image
    assert local == sorted(
        f"docs/images/{path.name}" for path in (REPO / "docs" / "images").iterdir()
    )
    # Each screenshot comes for the light and for the dark theme.
    light = {image for image in local if image.endswith("-light.png")}
    dark = {image for image in local if image.endswith("-dark.png")}
    assert len(light) == len(dark) == len(local) // 2
    assert {image.replace("-light.png", "-dark.png") for image in light} == dark


def test_readme_images_are_described() -> None:
    tags = re.findall(r"<img\b[^>]*>", README)
    assert tags
    assert all(re.search(r'\balt="[^"]+"', tag) for tag in tags)
    assert all(alt for alt in re.findall(r"!\[([^\]]*)\]\(", README))


# The one other repository the README names: the project it credits for
# earlier work on the same straps.
CREDITED_REPOSITORIES = {"https://github.com/muftiarfan/noop"}


def test_readme_addresses_name_this_repository() -> None:
    """Badges, the HACS link and the issue forms are those of this repository."""
    repository = MANIFEST["documentation"]
    owner, name = repository.split("/")[3:5]
    named = set(re.findall(r"https://github\.com/[\w.-]+/[\w.-]+", README))
    # The only other repositories named are the ones the README credits for
    # earlier work on the same straps.
    assert named == {repository} | CREDITED_REPOSITORIES
    addresses = [
        address
        for address in _repository_addresses(README)
        if not address.startswith(tuple(CREDITED_REPOSITORIES))
    ]
    assert addresses
    assert not [
        address for address in addresses if not _repository_address_resolves(address)
    ]
    # Someone with a problem is led to the choice of forms, someone with a
    # strap nobody has checked to the device report.
    assert f"{MANIFEST['issue_tracker']}/new/choose" in _targets(README)
    assert f"{MANIFEST['issue_tracker']}/new?template=device_report.yml" in _targets(
        README
    )
    badges = re.findall(rf"{re.escape(repository)}/actions/workflows/([\w.-]+)", README)
    assert badges
    assert set(badges) <= set(WORKFLOW_FILES)
    hacs = [
        target
        for target in _targets(README)
        if target.startswith("https://my.home-assistant.io/redirect/")
    ]
    redirect = "https://my.home-assistant.io/redirect/hacs_repository/"
    assert hacs == [f"{redirect}?owner={owner}&repository={name}&category=integration"]


def test_readme_entity_tables_name_the_entities() -> None:
    """The entity tables list every entity under the name Home Assistant shows."""
    documented = {(platform, name) for name, platform, _, _ in README_ENTITIES}
    assert documented == {
        (platform, _entity_name(platform, description))
        for platform, description in ENTITIES
    }
    # No two entities of a platform share a name, so each row is one entity.
    assert len(documented) == len(ENTITIES)
    # The tables of a strap list an entity once; a PowerPack has three of
    # those entities too.
    rows = Counter((platform, name) for name, platform, _, _ in README_ENTITIES)
    assert {entity for entity, count in rows.items() if count > 1} == {
        ("sensor", "Battery"),
        ("sensor", "Last sync"),
        ("sensor", "Signal strength"),
    }
    assert set(rows.values()) == {1, 2}


@pytest.mark.parametrize(
    ("name", "platform", "unit", "notes"),
    README_ENTITIES,
    ids=[f"{platform}-{name}" for name, platform, _, _ in README_ENTITIES],
)
def test_readme_entity_table_row(
    name: str, platform: str, unit: str, notes: str
) -> None:
    """The unit and the marks of a row are those of the entity description.

    The README marks an entity that has to be enabled by hand as disabled,
    and one that Home Assistant files under diagnostics as diagnostic.
    """
    (description,) = [
        description
        for description in DESCRIPTIONS[platform].values()
        if _entity_name(platform, description) == name
    ]
    if unit == "time":
        assert description.device_class is SensorDeviceClass.TIMESTAMP
    elif unit:
        assert description.native_unit_of_measurement == unit
    else:
        assert description.device_class is not SensorDeviceClass.TIMESTAMP
    assert ("disabled" in notes.lower()) == (
        not description.entity_registry_enabled_default
    )
    assert ("diagnostic" in notes.lower()) == (
        description.entity_category is EntityCategory.DIAGNOSTIC
    )


def test_readme_entity_tables_list_what_each_setup_has() -> None:
    """Five tables: what every strap has, what standalone mode adds, what
    reading the stored records adds, what is estimated from them, and what a
    PowerPack has."""
    tables = [
        {(README_PLATFORMS[row[1].partition(", ")[0]], row[0]) for row in table[1:]}
        for table in _tables(README)
        if table[0] == ["Entity", "Type", "Notes"]
    ]
    assert len(tables) == 5

    def entities(kind: DeviceKind, standalone: bool, stored_records: bool) -> set:
        coordinator = SimpleNamespace(
            kind=kind, standalone=standalone, reads_stored_records=stored_records
        )
        found = {
            (platform, _entity_name(platform, description))
            for platform in ("binary_sensor", "sensor")
            for description in DESCRIPTIONS[platform].values()
            if description.exists_fn(coordinator)
        }
        if standalone:
            # The button and the event are added for a standalone strap.
            found |= {
                (platform, _entity_name(platform, description))
                for platform in ("button", "event")
                for description in DESCRIPTIONS[platform].values()
            }
        return found

    broadcast = entities(DeviceKind.STRAP, False, False)
    standalone = entities(DeviceKind.STRAP, True, False)
    reading = entities(DeviceKind.STRAP, True, True)
    # What the estimate of sleep gives: the stage, and the last sleep.
    estimated = {
        ("sensor", _entity_name("sensor", description))
        for description in DESCRIPTIONS["sensor"].values()
        if description.key == "sleep_stage" or description.always_available
    }
    assert tables == [
        broadcast,
        standalone - broadcast,
        reading - standalone - estimated,
        estimated,
        entities(DeviceKind.POWERPACK, False, False),
    ]
    assert [len(table) for table in tables] == [6, 6, 7, 17, 3]


def test_repository_address_that_leads_nowhere() -> None:
    """The check of an address tells one that resolves from one that does not."""
    repository = MANIFEST["documentation"]
    for rest in (
        "",
        "/issues",
        "/issues/new/choose",
        "/issues/new?template=device_report.yml",
        "/issues/new?template=bug_report.yml",
        "#help-verify-your-strap",
        "/actions/workflows/ci.yml",
        "/actions/workflows/ci.yml/badge.svg",
    ):
        assert _repository_address_resolves(repository + rest), rest
    for rest in (
        "/issues/new?template=config.yml",
        "/issues/new?template=feature_request.yml",
        "/issues/new?template=device_report.md",
        "#help-verify-your-watch",
        "/actions/workflows/release.yml",
        "/wiki",
        "/blob/main/README.md",
    ):
        assert not _repository_address_resolves(repository + rest), rest
    assert not _repository_address_resolves(repository.replace("ha-", "") + "/issues")
    assert not _repository_address_resolves("https://github.com/")


def test_readme_help_section() -> None:
    """How to report a strap: numbered steps, then what the download holds."""
    assert "help-verify-your-strap" in _anchors(README)
    section = _section(README, "Help verify your strap")
    steps = re.findall(r"^(\d+)\. ", section, re.MULTILINE)
    assert steps
    assert [int(step) for step in steps] == list(range(1, len(steps) + 1))
    # One of the steps leads to the form for a device report.
    form = f"{MANIFEST['issue_tracker']}/new?template=device_report.yml"
    assert form in _targets(section)
    assert _bullets_after(section, "What the download holds")
    assert _bullets_after(section, "What is taken out")
    # The troubleshooting list sends the reader here.
    assert "#help-verify-your-strap" in _targets(_section(README, "Troubleshooting"))


def test_readme_lists_the_packets_that_are_counted_and_not_kept() -> None:
    """The kinds the README names are the kinds the integration does not keep."""
    section = _section(README, "Help verify your strap")
    (item,) = [
        item
        for item in _bullets_after(section, "What is taken out")
        if "counted and not kept" in item
    ]
    named = re.split(r", and |, | and ", item.split(": ", 1)[1].rstrip("."))
    # What each of them is in a packet: a packet type, and for an event or
    # an answer the number of the event or the command. None stands for any.
    kinds = {
        "console text": {(50, None)},
        "PowerPack events": {(54, None)},
        "answer about its PowerPack": {(36, 151)},
        "reads from an attached PowerPack": {(48, 109)},
        "stores when it starts": {(48, 61), (48, 62), (48, 112)},
    }
    assert len(named) == len(kinds)
    for words, phrase in zip(kinds, named, strict=True):
        assert words in phrase
    counted: set[tuple[int, int | None]] = set()
    for packet_type in range(256):
        numbers = {
            number
            for number in range(256)
            if carries_identity(bytes([packet_type, 0, number]))
        }
        if len(numbers) == 256:
            counted.add((packet_type, None))
        else:
            counted.update((packet_type, number) for number in numbers)
    assert counted == set().union(*kinds.values())


def test_readme_says_what_the_download_holds() -> None:
    """Services and packets are in the download; identifiers are redacted."""
    section = _section(README, "Help verify your strap")
    holds = " ".join(_bullets_after(section, "What the download holds"))
    device = _returned_keys(INTEGRATION / "coordinator.py", "diagnostics")
    assert "services" in holds
    assert "services" in device
    assert "packet" in holds
    assert "packets" in device
    assert "counters" in holds
    # What the session counts are numbers: nothing of a packet that was
    # refused is kept.
    assert _returned_keys(INTEGRATION / "link.py", "statistics") == [
        "dropped_bytes",
        "rejected_frames",
        "unmatched_replies",
    ]
    assert _returned_keys(
        INTEGRATION / "diagnostics.py", "async_get_config_entry_diagnostics"
    ) == ["entry", "device", "advertisement"]
    taken_out = " ".join(_bullets_after(section, "What is taken out"))
    for word, keys in (
        ("address", {"address", "source", "unique_id"}),
        ("Serial numbers", {"serial", "serial_tail"}),
        ("names", {"name", "title"}),
    ):
        assert word in taken_out
        assert keys <= TO_REDACT


def test_readme_examples_are_yaml() -> None:
    examples = _yaml_blocks(README)
    assert len(examples) == 4
    assert all(isinstance(example, dict) for example in examples)


def test_readme_examples_call_the_registered_action() -> None:
    calls = [
        mapping
        for example in _yaml_blocks(README)
        for mapping in _mappings(example)
        if str(mapping.get("action", "")).startswith(f"{DOMAIN}.")
    ]
    assert len(calls) == 1
    for call in calls:
        assert call["action"] == f"{DOMAIN}.{SERVICE_BUZZ}"
        assert set(call["data"]) <= set(SERVICES[SERVICE_BUZZ]["fields"])
        assert BUZZ_SCHEMA(call["data"]) == call["data"]


def test_readme_examples_name_entities_as_home_assistant_does() -> None:
    """An entity ID is made of the device's title and the entity's name."""
    used = set(
        re.findall(r"\b((?:sensor|binary_sensor|button|event)\.whoop_\w+)", README)
    )
    assert len(used) == 3
    possible = {
        f"{platform}.{slugify(f'{device_title(powerpack, "0001")} {name}')}"
        for platform, description in ENTITIES
        for powerpack in (False, True)
        if (name := _entity_name(platform, description))
    }
    assert used <= possible


def test_readme_names_the_stored_records_choices_by_their_labels() -> None:
    """Where the README tells what to choose, it uses the words of the form."""
    for label in STRINGS["selector"]["stored_records"]["options"].values():
        assert label in README, label
    fields = STRINGS["config"]["step"]["standalone"]["data"]
    assert f"*{fields['live_heart_rate']}*" in README


def test_readme_names_the_tested_home_assistant_releases() -> None:
    for file in REQUIREMENTS_FILES:
        assert f"`{file}`" in README
        assert f"Home Assistant {_tested_release(file)}" in README


def test_changelog_has_a_section_for_the_manifest_version() -> None:
    changelog = CHANGELOG_FILE.read_text(encoding="utf-8")
    sections = [heading for level, heading in _headings(changelog) if level == 2]
    assert sections
    releases = [
        re.fullmatch(r"(\d+\.\d+\.\d+), (\d{4}-\d{2}-\d{2})", heading)
        for heading in sections
    ]
    # Every section is a release: its version and the day it was made.
    assert all(releases), sections
    versions = [release.group(1) for release in releases if release]
    assert MANIFEST["version"] in versions
    # Newest first, and the manifest carries the newest.
    assert versions[0] == MANIFEST["version"]
    assert versions == sorted(set(versions), key=AwesomeVersion, reverse=True)
    days = [dt.date.fromisoformat(release.group(2)) for release in releases if release]
    assert days == sorted(days, reverse=True)
    # A release says what is in it.
    for section in changelog.split("\n## ")[1:]:
        assert re.search(r"^- \S", section, re.MULTILINE), section.splitlines()[0]


def test_protocol_notes_list_what_the_protocol_package_knows() -> None:
    """The tables of the protocol notes name the numbers the code uses."""
    tables = {
        tuple(table[0][:2]): table[1:]
        for table in _tables(PROTOCOL_NOTES_FILE.read_text(encoding="utf-8"))
    }

    def numbers(header: tuple[str, str]) -> list[int]:
        return [int(number) for row in tables[header] for number in row[0].split(", ")]

    commands = numbers(("No.", "Purpose"))
    assert len(set(commands)) == len(commands) == 12
    assert set(commands) == set(GEN5_ALLOWED_COMMANDS) | set(GEN4_ALLOWED_COMMANDS)
    # Every event the integration acts on is described. The notes may
    # describe more: events that were seen and are not used.
    events = numbers(("No.", "Event"))
    assert len(set(events)) == len(events)
    assert {int(event) for event in EventId} <= set(events)
    assert sorted(numbers(("Type", "Meaning"))) == sorted(
        int(packet_type) for packet_type in PacketType
    )


# --- Issue forms -------------------------------------------------------------


def test_issue_template_files() -> None:
    assert sorted(path.name for path in ISSUE_TEMPLATES.iterdir()) == [
        "bug_report.yml",
        "config.yml",
        "device_report.yml",
    ]
    assert [path.name for path in ISSUE_FORMS] == [
        "bug_report.yml",
        "device_report.yml",
    ]


def test_issue_template_settings() -> None:
    settings = yaml.safe_load(ISSUE_TEMPLATE_SETTINGS.read_text(encoding="utf-8"))
    assert isinstance(settings, dict)
    assert set(settings) <= {"blank_issues_enabled", "contact_links"}
    assert isinstance(settings["blank_issues_enabled"], bool)
    for link in settings.get("contact_links", []):
        assert set(link) == {"name", "url", "about"}
        assert all(isinstance(value, str) and value for value in link.values())


@pytest.mark.parametrize("path", ISSUE_FORMS, ids=lambda path: path.name)
def test_issue_form(path: Path) -> None:
    """What GitHub requires of an issue form, or it does not offer the form."""
    form = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(form, dict)
    assert {"name", "description", "body"} <= set(form)
    assert set(form) <= {
        "name",
        "description",
        "title",
        "labels",
        "assignees",
        "projects",
        "type",
        "body",
    }
    for key in ("name", "description", "title"):
        assert isinstance(form.get(key, "x"), str)
        assert form.get(key, "x").strip()
    labels = form.get("labels", [])
    assert isinstance(labels, list)
    assert all(isinstance(label, str) and label for label in labels)
    assert len(set(labels)) == len(labels)

    body = form["body"]
    assert isinstance(body, list)
    assert body
    fields = []
    for item in body:
        assert isinstance(item, dict)
        assert set(item) <= {"type", "id", "attributes", "validations"}
        assert item["type"] in {
            "markdown",
            "textarea",
            "input",
            "dropdown",
            "checkboxes",
        }
        attributes = item["attributes"]
        assert isinstance(attributes, dict)
        if item["type"] == "markdown":
            assert set(item) == {"type", "attributes"}
            assert set(attributes) == {"value"}
            assert isinstance(attributes["value"], str)
            assert attributes["value"].strip()
            continue
        fields.append(item)
        assert re.fullmatch(r"[A-Za-z0-9_-]+", item["id"])
        assert isinstance(attributes["label"], str)
        assert attributes["label"].strip()
        for key in ("description", "placeholder", "value", "render"):
            assert isinstance(attributes.get(key, "x"), str)
        validations = item.get("validations", {})
        assert set(validations) <= {"required"}
        assert isinstance(validations.get("required", False), bool)
        allowed = {
            "textarea": {"label", "description", "placeholder", "value", "render"},
            "input": {"label", "description", "placeholder", "value"},
            "dropdown": {"label", "description", "multiple", "options", "default"},
            "checkboxes": {"label", "description", "options"},
        }[item["type"]]
        assert set(attributes) <= allowed
        if item["type"] == "dropdown":
            options = attributes["options"]
            assert isinstance(options, list)
            assert options
            # A bare yes, no or number would not be read as text.
            assert all(isinstance(option, str) and option.strip() for option in options)
            assert len(set(options)) == len(options)
            # GitHub adds this choice itself where a dropdown is not required.
            assert "None" not in options
        if item["type"] == "checkboxes":
            assert attributes["options"]
            assert all(option["label"].strip() for option in attributes["options"])
    # A form needs something to fill in, and tells its fields apart.
    assert fields
    identifiers = [item["id"] for item in fields]
    assert len(set(identifiers)) == len(identifiers)
    field_labels = [item["attributes"]["label"] for item in fields]
    assert len(set(field_labels)) == len(field_labels)
    # At least one field has to be filled in.
    assert any(item.get("validations", {}).get("required") for item in fields)


def test_issue_forms_differ() -> None:
    forms = [yaml.safe_load(path.read_text(encoding="utf-8")) for path in ISSUE_FORMS]
    for key in ("name", "description", "title"):
        assert len({form[key] for form in forms}) == len(forms)


@pytest.mark.parametrize(
    "path", sorted(ISSUE_TEMPLATES.glob("*.yml")), ids=lambda path: path.name
)
def test_issue_template_addresses_resolve(path: Path) -> None:
    """Every address in a template is one of this repository that exists."""
    text = path.read_text(encoding="utf-8")
    everything = re.findall(r"https?://[^\s)\"'>\]`]+", text)
    addresses = _repository_addresses(text)
    # No address of another site.
    assert everything == addresses
    assert not [
        address for address in addresses if not _repository_address_resolves(address)
    ]


def test_issue_forms_lead_to_each_other_and_to_the_readme() -> None:
    """The form for a problem names the device report, which names the README."""
    repository = MANIFEST["documentation"]
    by_name = {
        path.name: _repository_addresses(path.read_text(encoding="utf-8"))
        for path in ISSUE_FORMS
    }
    assert by_name == {
        "bug_report.yml": [f"{repository}/issues/new?template=device_report.yml"],
        "device_report.yml": [f"{repository}#help-verify-your-strap"],
    }


def test_device_report_asks_about_what_the_integration_tells_apart() -> None:
    """The choices of the device report follow the modes of the integration."""
    form = yaml.safe_load(
        (ISSUE_TEMPLATES / "device_report.yml").read_text(encoding="utf-8")
    )
    fields = {item["id"]: item for item in form["body"] if "id" in item}
    modes = fields["mode"]["attributes"]["options"]
    # One choice for each mode, and one for where there is none.
    assert len(modes) == len(Mode) + 1
    for mode, option in zip(Mode, modes, strict=False):
        assert option.lower().startswith(mode.value)
    assert fields["mode"]["validations"] == {"required": True}
    assert fields["device"]["validations"] == {"required": True}
    assert "diagnostics" in fields


@pytest.mark.parametrize("path", PUBLISHED_TEXTS, ids=_relative_id)
def test_published_text_has_no_unwanted_words(path: Path) -> None:
    """Nothing published says who wrote it, or uses a maker's inside names."""
    assert _unwanted_words(path.read_text(encoding="utf-8")) == []


def test_published_texts_are_found() -> None:
    names = {_relative_id(path) for path in PUBLISHED_TEXTS}
    assert {
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        "docs/protocol.md",
        "hacs.json",
        ".github/ISSUE_TEMPLATE/bug_report.yml",
        ".github/ISSUE_TEMPLATE/config.yml",
        ".github/ISSUE_TEMPLATE/device_report.yml",
        ".github/workflows/ci.yml",
        f"custom_components/{DOMAIN}/strings.json",
        f"custom_components/{DOMAIN}/translations/en.json",
        f"custom_components/{DOMAIN}/protocol/redact.py",
        "scripts/audit_no_secrets.py",
        "tests/test_repo.py",
        "tests/fixtures/whoop5_app_session.json",
    } <= names
    assert not [name for name in names if name.startswith((".git/", ".ruff_cache/"))]


def test_unwanted_words_are_found() -> None:
    """The check itself: it finds what it looks for, and not the product."""
    assert _unwanted_words("Home Assistant, Home\nAssistant, home-assistant") == []
    assert _unwanted_words("homeassistant and pytest-homeassistant") == []
    assert _unwanted_words("a WHOOP strap and its PowerPack") == []
    made_up = [
        "written by an " + "A" + "I",
        "an " + "assis" + "tant wrote this",
        "Co-Auth" + "ored-By: someone",
        "the Puf" + "fin protocol",
        "reverse" + "-engineered",
        "a ha" + "ck",
    ]
    for text in made_up:
        assert len(_unwanted_words(text)) == 1, text


# --- GitHub configuration ----------------------------------------------------


def test_workflow_files() -> None:
    assert sorted(path.name for path in WORKFLOWS.iterdir()) == WORKFLOW_FILES
    assert {"ci.yml", "validate.yml"} <= set(WORKFLOW_FILES)


@pytest.mark.parametrize("name", WORKFLOW_FILES)
def test_workflow_is_least_privilege(name: str) -> None:
    """Each workflow only reads the repository and cancels superseded runs."""
    workflow = _load_workflow(name)
    assert workflow["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in workflow["jobs"].values())
    assert workflow["concurrency"]["group"]
    assert workflow["concurrency"]["cancel-in-progress"] is True
    assert all(job.get("timeout-minutes") for job in workflow["jobs"].values())


@pytest.mark.parametrize("name", WORKFLOW_FILES)
def test_workflow_actions_have_a_ref(name: str) -> None:
    """Every action is referenced with an explicit version, branch or commit."""
    uses = [
        step["uses"] for step in _workflow_steps(_load_workflow(name)) if "uses" in step
    ]
    assert uses
    assert all(re.fullmatch(r"[\w./-]+@[\w.-]+", action) for action in uses)


def test_validate_workflow() -> None:
    """The validation workflow runs hassfest and the HACS action on a schedule."""
    workflow = _load_workflow("validate.yml")
    assert set(workflow["on"]) == {
        "push",
        "pull_request",
        "schedule",
        "workflow_dispatch",
    }
    assert workflow["on"]["schedule"][0]["cron"]

    hassfest = [step.get("uses", "") for step in workflow["jobs"]["hassfest"]["steps"]]
    # hassfest validates the files in the workspace, so it needs a checkout.
    assert hassfest[0].startswith("actions/checkout@")
    assert any(
        action.startswith("home-assistant/actions/hassfest@") for action in hassfest
    )

    hacs = [
        step
        for step in workflow["jobs"]["hacs"]["steps"]
        if step.get("uses", "").startswith("hacs/action@")
    ]
    assert len(hacs) == 1
    assert hacs[0]["with"] == {"category": "integration"}


def test_ci_workflow() -> None:
    """The CI workflow lints, checks formatting and tests on both environments."""
    workflow = _load_workflow("ci.yml")
    assert {"push", "pull_request"} <= set(workflow["on"])

    ruff = [
        step
        for step in workflow["jobs"]["ruff"]["steps"]
        if step.get("uses", "").startswith("astral-sh/ruff-action@")
    ]
    assert [step["with"].get("args", "check") for step in ruff] == [
        "check",
        "format --check",
    ]
    # Lint with the same ruff version as the local environment.
    assert all(step["with"]["version-file"] == "requirements_test.txt" for step in ruff)

    tests = workflow["jobs"]["tests"]
    # A failure on one Home Assistant release does not hide the other result.
    assert tests["strategy"]["fail-fast"] is False
    # Only "include" entries: each one is a job of its own.
    assert set(tests["strategy"]["matrix"]) == {"include"}
    assert "${{ matrix.ha }}" in tests["name"]
    (python,) = [
        step
        for step in tests["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert python["with"] == {
        "python-version": "3.14",
        "cache": "pip",
        # The cache of one environment is not reused for the other.
        "cache-dependency-path": "${{ matrix.requirements }}",
    }
    commands = [step["run"] for step in tests["steps"] if "run" in step]
    assert commands[0] == "python -m pip install -r ${{ matrix.requirements }}"
    assert commands[1].startswith("python -m pytest")
    assert f"--cov=custom_components.{DOMAIN}" in commands[1]
    assert len(commands) == 2


def test_ci_tests_both_environments() -> None:
    """The tests run on the current release and on the oldest supported one."""
    matrix = _ci_matrix()
    assert [entry["requirements"] for entry in matrix] == REQUIREMENTS_FILES
    assert all(set(entry) == {"ha", "requirements"} for entry in matrix)
    current, oldest = (entry["ha"] for entry in matrix)
    assert AwesomeVersion(current) > AwesomeVersion(oldest.split()[0])
    assert oldest.split()[1:] == ["(minimum)"]


def test_ci_names_installed_home_assistant_release() -> None:
    """The workflow names the release that the running environment installs."""
    assert _tested_release(_environment_file()) == HA_VERSION


def test_ci_tests_on_the_python_version_the_linter_targets() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    target = pyproject["tool"]["ruff"]["target-version"]
    versions = [
        step["with"]["python-version"]
        for step in _workflow_steps(_load_workflow("ci.yml"))
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert versions
    assert {f"py{version.replace('.', '')}" for version in versions} == {target}


# --- Test requirements -------------------------------------------------------


@pytest.mark.parametrize("file", REQUIREMENTS_FILES)
def test_requirements_are_pinned(file: str) -> None:
    """Each requirements file pins everything, starting with its helper package."""
    requirements = _requirements(file)
    assert {HELPER_PACKAGES[file], "pytest-cov", "ruff"} <= set(requirements)
    # One environment, one helper package: they provide the same fixtures.
    assert not (set(HELPER_PACKAGES.values()) - {HELPER_PACKAGES[file]}) & set(
        requirements
    )
    assert not [name for name, item in requirements.items() if _pin(item) is None]


def test_requirements_files_share_lint_version() -> None:
    """Both environments lint with the ruff version the CI workflow uses."""
    ruff = {_pin(_requirements(file)["ruff"]) for file in REQUIREMENTS_FILES}
    assert len(ruff) == 1


def test_one_helper_package_is_installed() -> None:
    """The environment has one of the two helper packages, never both."""
    installed = [
        package
        for package in HELPER_PACKAGES.values()
        if _installed_version(package) is not None
    ]
    assert len(installed) == 1


def test_requirements_match_environment() -> None:
    """Every pin of the environment's requirements file is what is installed."""
    pins = _environment_pins()
    assert {name: _installed_version(name) for name in pins} == pins


def test_helper_package_selects_home_assistant() -> None:
    """The helper package is the one made for the installed Home Assistant."""
    assert _helper_pins(_environment_file())["homeassistant"] == HA_VERSION


@pytest.mark.parametrize("file", REQUIREMENTS_FILES)
def test_requirements_file_names_its_home_assistant_release(file: str) -> None:
    """The comments of a requirements file name the release the workflow names."""
    text = (REPO / file).read_text(encoding="utf-8")
    assert f"homeassistant=={_tested_release(file)}" in text


@pytest.mark.parametrize("component", ["bluetooth", "usb"])
def test_requirements_include_core_bluetooth_stack(component: str) -> None:
    """The Bluetooth libraries are pinned exactly as Home Assistant pins them.

    The pin is either in the requirements file or comes with the helper
    package and the extras the file asks for. Nothing is left to the resolver.
    """
    pins = _environment_pins()
    required = _core_requirements(component)
    assert required
    assert {name: pins.get(name) for name in required} == required
    assert {name: _installed_version(name) for name in required} == required


# --- Source code -------------------------------------------------------------


def test_source_files_found() -> None:
    """The source checks below run on the integration and its protocol package."""
    assert INTEGRATION / "__init__.py" in SOURCE_FILES
    assert INTEGRATION / "coordinator.py" in SOURCE_FILES
    assert sorted(path.name for path in PROTOCOL_FILES) == [
        "__init__.py",
        "advertisement.py",
        "const.py",
        "framing.py",
        "hrv.py",
        "records.py",
        "redact.py",
    ]
    assert set(PROTOCOL_FILES) < set(SOURCE_FILES)


@pytest.mark.parametrize(
    "path",
    [
        *SOURCE_FILES,
        *sorted((REPO / "scripts").glob("*.py")),
        *TEST_FILES,
        HELPERS_FILE,
    ],
    ids=_relative_id,
)
def test_no_future_import(path: Path) -> None:
    """Python 3.14 evaluates annotations lazily without it."""
    assert not [module for _, module, _ in _imports(path) if module == "__future__"]


@pytest.mark.parametrize("path", PROTOCOL_FILES, ids=_relative_id)
def test_protocol_package_is_standalone(path: Path) -> None:
    """The protocol only imports the standard library and its own modules."""
    for level, module, _ in _imports(path):
        if level:
            # A relative import that stays inside the protocol package.
            assert level == 1
        else:
            assert module.split(".")[0] in sys.stdlib_module_names


def test_third_party_imports_are_provided() -> None:
    """Whatever the integration imports is installed with it."""
    imported = {
        module.split(".")[0]
        for path in SOURCE_FILES
        for level, module, _ in _imports(path)
        if level == 0
    } - set(sys.stdlib_module_names)
    assert imported == {"bleak", "bleak_retry_connector", "homeassistant", "probatio"}
    # Listed in the manifest.
    assert "bleak-retry-connector" in {
        canonicalize_name(Requirement(line).name) for line in MANIFEST["requirements"]
    }
    # Comes with the Bluetooth integration, which the manifest depends on
    # through its adapters.
    assert "bleak" in _core_requirements("bluetooth")
    assert _load_json(HA_COMPONENTS / "bluetooth_adapters" / "manifest.json")[
        "dependencies"
    ] == ["bluetooth"]
    # Comes with Home Assistant itself.
    assert "probatio" in {
        canonicalize_name(Requirement(line).name)
        for line in metadata.requires("homeassistant") or []
    }


# --- Test helpers ------------------------------------------------------------


def test_pytest_configuration() -> None:
    """pytest is set up the way the Home Assistant test helpers need it."""
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    config = pyproject["tool"]["pytest"]["ini_options"]
    assert config["asyncio_mode"] == "auto"
    assert config["testpaths"] == ["tests"]
    # Current Home Assistant releases must be imported before httpx is, and
    # the pytest plugin of respx would import httpx.
    assert "-p no:respx" in config["addopts"]
    # Deprecation warnings raised for the integration's code fail the tests.
    assert (
        f"error::DeprecationWarning:custom_components\\.{DOMAIN}"
        in config["filterwarnings"]
    )
    assert pyproject["tool"]["coverage"]["run"]["source"] == [
        f"custom_components.{DOMAIN}"
    ]


@pytest.mark.parametrize("path", TEST_FILES, ids=lambda path: path.name)
def test_helpers_are_imported_from_one_place(path: Path) -> None:
    """No test module imports a helper package itself: tests/helpers.py does."""
    assert not [
        module
        for level, module, _ in _imports(path)
        if level == 0 and module.split(".")[0] in HELPER_MODULES
    ]


def test_helpers_module_knows_both_packages() -> None:
    """tests/helpers.py imports the helpers from either package."""
    assert HELPERS_FILE not in TEST_FILES
    assert Path(__file__) in TEST_FILES
    imported = {
        module.split(".")[0]
        for level, module, _ in _imports(HELPERS_FILE)
        if level == 0
    }
    assert imported >= HELPER_MODULES
