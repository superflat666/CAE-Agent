"""No MCP or web framework dependency; test the actual approval gate."""
import asyncio
import unittest
from confirmation import ConfirmationGate


class TestConfirmation(unittest.IsolatedAsyncioTestCase):
    async def test_one_use_and_reissue(self):
        gate = ConfirmationGate()
        gate.turn_id = 'turn'
        a = asyncio.get_running_loop().create_future()
        first = gate.arm_confirmation(a, ('approve', 'revise', 'abort'))
        self.assertFalse(gate.confirm('turn', 'approve'))
        self.assertTrue(gate.confirm(first, 'revise', 'change'))
        self.assertEqual(a.result()['comment'], 'change')
        self.assertFalse(gate.confirm(first, 'approve'))
        gate.clear_confirmation()
        b = asyncio.get_running_loop().create_future()
        second = gate.arm_confirmation(b, ('approve', 'abort'))
        self.assertNotEqual(first, second)
        self.assertFalse(gate.confirm(first, 'approve'))
        self.assertFalse(gate.confirm(second, 'revise'))
        self.assertFalse(b.done())
        self.assertTrue(gate.confirm(second, 'approve'))
        self.assertEqual(b.result()['decision'], 'approve')
        gate.clear_confirmation()
        self.assertFalse(gate.confirm(second, 'approve'))

    async def test_cancelled_future(self):
        gate = ConfirmationGate()
        gate.turn_id = 'turn'
        f = asyncio.get_running_loop().create_future()
        token = gate.arm_confirmation(f, ('approve',))
        f.cancel()
        self.assertFalse(gate.confirm(token, 'approve'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
