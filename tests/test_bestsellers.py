from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from bestsellers import Bestsellers


class RankingTest(IsolatedAsyncioTestCase):
    async def test_rank_and_refresh(self):
        db = AsyncMock()
        db._req.return_value = [dict(product_key=k, quantity=n) for k, n in
                                [('a', 1), ('b', 2), ('b', 1), ('gone', 10), ('empty', 9)]]
        products = [dict(key=k, max=1, stock=int(k != 'empty'), usd=1) for k in ['a','b','empty','new']]
        rank = Bestsellers()
        self.assertEqual(await rank.available(db, products), ['b','a'])
        self.assertEqual(db._req.call_args.kwargs['params']['status'], 'eq.completed')
        products[1]['stock'] = 0
        self.assertEqual(await rank.available(db, products), ['a'])
        self.assertEqual(db._req.await_count, 1)
        rank.invalidate()
        db._req.return_value = []
        self.assertEqual(await rank.available(db, products), [])
