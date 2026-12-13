"""The boot gate must read the live Agent states instead of a stale snapshot.

Regression for the logo-only gate: the wait used to capture ``boot_state``
once, so an Agent that was still ``pending`` when the banner appeared kept the
gate closed after it had already come online.
"""
import io
import re
import unittest

from orchestrator import banner


class GateWaitLiveStateTest(unittest.TestCase):
    def _driver(self, boot_state, flips, *, limit=50):
        naps = []

        def sleep(seconds):
            naps.append(seconds)
            if len(naps) > limit:
                raise AssertionError(
                    'the gate never re-read boot_state; it kept the snapshot taken '
                    'before the wait began'
                )
            step = flips.get(len(naps))
            if step:
                boot_state.update(step)

        return naps, sleep

    def test_a_pending_agent_releases_on_the_tick_it_comes_online(self):
        boot_state = {'assistant': 'pending', 'support': 'pending'}
        naps, sleep = self._driver(
            boot_state,
            {3: {'assistant': 'online'}},
        )

        banner.wait_for_gate_states(boot_state, frozenset({'assistant'}), sleep=sleep)

        self.assertEqual(3, len(naps))
        self.assertEqual('pending', boot_state['support'])

    def test_the_verdict_follows_the_current_state_not_the_first_one(self):
        # Flipping on the very first tick proves the loop reads the dict again
        # after each nap instead of holding the values it started with.
        boot_state = {'assistant': 'pending'}
        naps, sleep = self._driver(boot_state, {1: {'assistant': 'online'}})

        banner.wait_for_gate_states(boot_state, frozenset({'assistant'}), sleep=sleep)

        self.assertEqual(1, len(naps))

    def test_agents_outside_the_gate_do_not_hold_the_release(self):
        boot_state = {'assistant': 'online', 'support': 'pending'}
        naps, sleep = self._driver(boot_state, {})

        banner.wait_for_gate_states(boot_state, frozenset({'assistant'}), sleep=sleep)

        self.assertEqual([], naps)

    def test_failed_and_local_states_also_settle_the_gate(self):
        for settled in ('online', 'local', 'failed'):
            boot_state = {'assistant': 'pending'}
            naps, sleep = self._driver(boot_state, {1: {'assistant': settled}})
            banner.wait_for_gate_states(boot_state, frozenset({'assistant'}), sleep=sleep)
            self.assertEqual(1, len(naps), settled)

    def test_an_empty_selection_still_waits_for_the_boot_state(self):
        # ``() or boot_state`` fallback: a gate with no matching names must not
        # pass vacuously while the real Agents are still pending.
        boot_state = {'assistant': 'pending'}
        naps, sleep = self._driver(boot_state, {2: {'assistant': 'online'}})

        banner.wait_for_gate_states(boot_state, frozenset({'nobody'}), sleep=sleep)

        self.assertEqual(2, len(naps))

    def test_the_banner_waits_through_the_live_helper(self):
        source = io.open('orchestrator/banner.py', encoding='utf-8').read()
        start = source.index('def _show_animated_startup_banner(')
        block = source[start:]
        self.assertIn(
            'wait_for_gate_states(boot_state, gate_agents, sleep=_sleep)',
            block,
        )
        self.assertNotRegex(block, re.compile(r'for value in gate\.values\(\)'))


if __name__ == '__main__':
    unittest.main()
