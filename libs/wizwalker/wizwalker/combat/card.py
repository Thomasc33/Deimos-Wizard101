import asyncio

from loguru import logger
from typing import List, Optional, Union

import wizwalker


# TODO: add way to cast divide spells (remember to click the confirm button after targeting)
#  cast_divide?
class CombatCard:
    """
    Represents a spell card
    """

    def __init__(
        self,
        combat_handler,
        spell_window: "wizwalker.memory.window.DynamicWindow",
    ):
        self.combat_handler = combat_handler

        self._spell_window = spell_window

    # TODO: add checks before casting
    async def cast(
        self,
        target: Union["CombatCard", "wizwalker.combat.CombatMember", "List", None],
        *,
        sleep_time: Optional[float] = 1.0,
        debug_paint: bool = False,
    ):
        """
        Cast this Card on another Card; a Member or with no target

        Args:
            target: Card, Member, or None if there is no target
            sleep_time: How long to sleep after enchants and between multicasts or None for no sleep
            debug_paint: If the card should be highlighted before clicking
        """
        mouse = self.combat_handler.client.mouse_handler
        cards_len_before = len(await self.combat_handler.get_cards())

        if isinstance(target, CombatCard):
            # enchant: card onto card, hand shrinks by one when it takes
            for attempt in range(4):
                if attempt % 2 == 0:  # (re)select the enchant
                    await mouse.click_window(self._spell_window)
                    if sleep_time is not None:
                        await asyncio.sleep(sleep_time)
                await mouse.set_mouse_position_to_window(target._spell_window)
                if sleep_time is not None:
                    await asyncio.sleep(sleep_time)
                if debug_paint:
                    await target._spell_window.debug_paint()
                await mouse.click_window(target._spell_window)
                if await self._hand_shrank(cards_len_before, 3.0):
                    break
                logger.debug(f"cast: enchant didn't take (attempt {attempt + 1}), retrying")
            # wiz can't keep up with how fast we can cast
            if sleep_time is not None:
                await asyncio.sleep(sleep_time)

        elif target is None:
            for attempt in range(3):
                await mouse.click_window(self._spell_window)
                if await self._hand_shrank(cards_len_before, 2.5):
                    break
                logger.debug(f"cast: click on the card didn't take (attempt {attempt + 1}), retrying")

        elif isinstance(target, List):
            await mouse.click_window(self._spell_window)

            # see above
            if sleep_time is not None:
                await asyncio.sleep(sleep_time)

            for t in target:
                await mouse.click_window(await t.get_health_text_window())
                if sleep_time is not None:
                    await asyncio.sleep(sleep_time)

            confirm_window = (await self.combat_handler.client.root_window.get_windows_with_name("ConfirmTargetsWindow"))[0]
            if await confirm_window.is_visible():
                try:
                    await mouse.click_window_with_name("ConfirmTargetsConfirm")
                except ValueError:
                    pass

        else:
            for attempt in range(4):
                if attempt % 2 == 0:  # (re)select the card; odd tries only re-click the target
                    await mouse.click_window(self._spell_window)
                    # see above
                    if sleep_time is not None:
                        await asyncio.sleep(sleep_time)
                await mouse.click_window(await target.get_health_text_window())
                if await self._hand_shrank(cards_len_before, 2.5):
                    break
                logger.debug(f"cast: targeted cast didn't take (attempt {attempt + 1}), retrying")

    async def _hand_shrank(self, before: int, timeout: float) -> bool:
        """True once fewer cards show than before (the cast took / the hand closed)."""
        loop = asyncio.get_event_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            try:
                if len(await self.combat_handler.get_cards()) < before:
                    return True
            except Exception:
                return True  # hand gone (round over / battle ended)
            await asyncio.sleep(0.15)
        return False

    async def discard(self, *, sleep_time: Optional[float] = 1.0):
        """
        Discard this Card

        Args:
            sleep_time: Time to sleep after discard or None to not
        """
        cards_len_before = len(await self.combat_handler.get_cards())
        await self.combat_handler.client.mouse_handler.click_window(
            self._spell_window, right_click=True
        )

        # wait until card number goes down
        while len(await self.combat_handler.get_cards()) > cards_len_before:
            await asyncio.sleep(0.1)

        if sleep_time is not None:
            await asyncio.sleep(sleep_time)

    # TODO: 2.0 rename get_* effects to just attr name i.e async def graphical_spell
    async def get_graphical_spell(
        self,
    ) -> "wizwalker.memory.memory_objects.spell.DynamicGraphicalSpell":
        """
        The GraphicalSpell with information about this card
        """
        res = await self._spell_window.maybe_graphical_spell()
        if res is None:
            raise ValueError("Graphical spell not found; probably reading too fast")

        return res

    async def wait_for_graphical_spell(
        self,
        *,
        timeout: float = 2,
    ) -> "wizwalker.memory.memory_objects.spell.DynamicGraphicalSpell":
        """
        Wait for GraphicalSpell

        Raises:
            ExceptionalTimeout: if passed timeout; getting graphical spell took too long
        """
        return await wizwalker.utils.maybe_wait_for_value_with_timeout(
            self.get_graphical_spell, inverse_value=True, timeout=timeout
        )

    async def get_spell_effects(
        self,
    ) -> List["wizwalker.memory.memory_objects.spell_effect.DynamicSpellEffect"]:
        spell = await self.wait_for_graphical_spell()
        return await spell.spell_effects()

    async def name(self) -> str:
        """
        The name of this card
        """
        graphical_spell = await self.wait_for_graphical_spell()
        spell_template = await graphical_spell.spell_template()
        return await spell_template.name()

    async def display_name_code(self) -> str:
        """
        The display name code of this card
        """
        graphical_spell = await self.wait_for_graphical_spell()
        spell_template = await graphical_spell.spell_template()
        return await spell_template.display_name()

    async def display_name(self) -> str:
        """
        the display name of this card
        """
        code = await self.display_name_code()
        return await self.combat_handler.client.cache_handler.get_langcode_name(code)

    async def type_name(self) -> str:
        """
        The type name of this card
        """
        graphical_spell = await self.wait_for_graphical_spell()
        spell_template = await graphical_spell.spell_template()
        return await spell_template.type_name()

    async def template_id(self) -> int:
        """
        This card's template id
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.template_id()

    async def spell_id(self) -> int:
        """
        This card's spell id
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.spell_id()

    async def accuracy(self) -> int:
        """
        Current accuracy of this card
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.accuracy()

    async def is_castable(self) -> bool:
        """
        If this card can be casted
        """
        spell_window = self._spell_window
        return not await spell_window.maybe_spell_grayed()

    async def is_enchanted(self) -> bool:
        """
        If this card is enchanted or not
        """
        grapical_spell = await self.wait_for_graphical_spell()
        return await grapical_spell.enchantment() != 0

    async def is_treasure_card(self) -> bool:
        """
        If this card is a treasure card
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.treasure_card()

    async def is_item_card(self) -> bool:
        """
        If this card is an item card
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.item_card()

    async def is_side_board(self) -> bool:
        """
        If this card is from the side deck
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.side_board()

    async def is_cloaked(self) -> bool:
        """
        If this card is cloaked
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.cloaked()

    async def is_enchanted_from_item_card(self) -> bool:
        """
        If this card was enchanted from an item card
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.enchantment_spell_is_item_card()

    async def is_pve_only(self) -> bool:
        """
        If this card can only be used in pve
        """
        graphical_spell = await self.wait_for_graphical_spell()
        return await graphical_spell.pve()
