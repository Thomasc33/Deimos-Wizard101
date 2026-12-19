from wizwalker import Client, utils
from wizwalker.combat import CombatCard
from wizwalker.memory.memory_objects.enums import EffectTarget, SpellEffects
from wizwalker.memory.memory_objects.spell_effect import DynamicSpellEffect
from wizwalker.extensions.wizsprinter import CombatConfigProvider
from wizwalker.extensions.wizsprinter.combat_backends.backend_base import BaseCombatBackend
from wizwalker.extensions.wizsprinter.combat_backends.combat_api import CombatConfig, TargetType, SpellType, TemplateSpell
from wizwalker.extensions.wizsprinter.combat_backends.config_backend import get_sprinty_grammar, Lark, TreeToConfig
from wizwalker.extensions.wizsprinter import SprintyCombat
from typing import List, Dict, Tuple
# from wizwalker.client import Client

import re


default_config = 'Mass | "Detonate All 200 - Amulet" | Willcast @ enemy & Willcast @ boss & "Pet - Sharpened Blade" @ spell(any<blade>) & "Sharpened Blade - Amulet" @ spell(any<blade>) & Sharpened @ spell(any<blade>) & Sharpened @ spell(any<blade>) & "Potent Trap - Amulet" @ spell("Feint") & "Potent Trap - Tear" @ spell("Feint") & "Potent Trap - Tear" @ spell(any<trap>) & "Potent Trap - Amulet" @ spell(any<trap>) & Potent @ spell(any<trap>) & Potent @ spell(any<trap>) & any<mod_damage> @ spell(any<damage>) & any<mod_damage> @ spell(any<damage>) & any<blade> @ self | any<trap> @ boss | any<trap> @ enemy | any<aura> | any<global> | any<damage&aoe> @ aoe | any<damage> @ boss | any<damage> @ enemy | any<damage> @ enemies | ?(self.health < 25%) any<heal> @ self'
# "any<damage>[epic] @ enemy | any<damage>[colossal] @ enemy | any<damage>[gargantuan] @ enemy | any<damage>[monstrous] @ enemy | any<damage>[giant] @ enemy | any<damage>[strong] @ enemy"

class StrCombatConfigProvider(CombatConfigProvider):
    '''
    Handles string-based combat configuration. The GUI handles files so this is modified to just use a string.
    '''
    def __init__(self, config_data: str = "", cast_time: float = 0.2):
        super(CombatConfigProvider, self).__init__(cast_time) #Bypass init function of parent
        self.filename = "Config"
        self.config: CombatConfig = self.parse_config(config_data)

    async def handle_no_cards_given(self):
        raise RuntimeError("Full config fail! Config might be empty or contains only explicit rounds. Consider adding a pass or something else.")

    def parse_config(self, file_contents) -> CombatConfig:
        grammar = get_sprinty_grammar()

        parser = Lark(grammar)
        tree = parser.parse(file_contents)
        return self._expand_config(TreeToConfig().transform(tree))



def delegate_combat_configs(input_data: str, fallback_clients: int = 1, line_seperator: str = "\n") -> Dict[int, str]:
    '''
    Handles turning a raw string of file content into a dict of client combat configs.

    Args:
    - input_data (str): File content to use
    - fallback_clients(int): In the event of no clients specified, use the
    - line_seperator (str): Symbol or string that seperates lines of the file, newline by default
    '''

    config_lines = input_data.split(line_seperator)
    client_configs: Dict[int, str] = {}

    #Match number in "###pX", where X is a number. This determines the client index. This also strips all whitespace.
    pattern = re.compile(r'###\s*p\s*(\d+)')
    client_to_match = -1
    local_configs: List[str] = []

    for i, line in enumerate(config_lines):
        client_match = re.search(pattern, line)
        if client_match is not None:
            if client_to_match != -1:
                client_configs[client_to_match] = line_seperator.join(local_configs)
            client_to_match = int(client_match.group(1)) - 1
            local_configs.clear()
            continue

        local_configs.append(line)

    #If no client was ever specified, just assign entire config to all clients
    if client_to_match == -1:
        for i in range(fallback_clients):
            client_configs[i] = line_seperator.join(config_lines)

    else:
        client_configs[client_to_match] = line_seperator.join(local_configs)

    return client_configs


_SECTION = re.compile(r"^\s*###\s*(.+?)\s*$")


def _client_labels(client) -> List[str]:
    labels = []
    for attr in ("title", "account_name", "wizard_name", "school_name"):
        v = getattr(client, attr, None)
        if v:
            labels.append(str(v).strip().lower())
    return labels


def resolve_client_combat_configs(input_data: str, clients: list, default: str) -> List[tuple]:
    """
    Per-client playstyles from one file. Sections start with a header line:

        ###p1             - client index (as before; changes every launch)
        ###MyAccount      - vault account nickname
        ###MyWizardName   - wizard name (when Deimos knows it)
        ###storm          - school (fire, ice, storm, myth, life, death, balance)
        ###default        - clients no other section names

    Lines before the first header also act as the default. Matching is
    case-insensitive; a name header matches if it equals, or is contained in,
    one of the client's labels (title, account, wizard name).
    """
    sections: List[tuple] = []
    current = None
    lines: List[str] = []
    for line in input_data.split("\n"):
        m = _SECTION.match(line)
        if m:
            sections.append((current, "\n".join(lines)))
            current = m.group(1).strip().lower()
            lines = []
            continue
        lines.append(line)
    sections.append((current, "\n".join(lines)))

    fallback = None
    named: List[tuple] = []
    for label, body in sections:
        if not body.strip():
            continue
        if label is None or label == "default":
            fallback = body
        else:
            named.append((label, body))

    out: List[tuple] = []
    for i, client in enumerate(clients):
        labels = _client_labels(client)
        chosen = None
        # exact label first (so "acct1" doesn't grab "acct12"), then
        # p-index, then substring
        for label, body in named:
            if label in labels:
                chosen = body
                break
        if chosen is None:
            for label, body in named:
                pm = re.fullmatch(r"p\s*(\d+)", label)
                if pm and int(pm.group(1)) - 1 == i:
                    chosen = body
                    break
        if chosen is None:
            for label, body in named:
                if re.fullmatch(r"p\s*(\d+)", label):
                    continue
                if any(label in l for l in labels):
                    chosen = body
                    break
        out.append((client, chosen if chosen is not None else (fallback if fallback is not None else default)))
    return out
