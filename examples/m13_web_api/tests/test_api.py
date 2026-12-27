import unittest

from host.api import ApiError, ItemStore, validate_item


class WebApiUnitTests(unittest.TestCase):
    def test_validate_item_accepts_valid_and_trims_name(self):
        self.assertEqual(validate_item({"name": "  alpha ", "value": 2.5}), ("alpha", 2.5))
        self.assertEqual(validate_item({"name": "n", "value": 3}), ("n", 3))

    def test_validate_item_rejects_bad_payloads(self):
        cases = [
            ([], "body"),
            ({"value": 1}, "name"),
            ({"name": "", "value": 1}, "name"),
            ({"name": "x"}, "value"),
            ({"name": "x", "value": True}, "value"),
            ({"name": "x", "value": "1"}, "value"),
            ({"name": "x", "value": 1, "extra": 2}, "extra"),
        ]
        for payload, field in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ApiError) as ctx:
                    validate_item(payload)
                self.assertEqual(ctx.exception.code, "validation_error")
                self.assertEqual(ctx.exception.details["field"], field)

    def test_store_ids_and_limit(self):
        store = ItemStore()
        a = store.create("a", 1)
        b = store.create("b", 2)
        self.assertEqual((a["id"], b["id"]), (1, 2))
        self.assertEqual([i["name"] for i in store.list(limit=1)], ["a"])
        self.assertEqual(store.get(2)["name"], "b")
        self.assertIsNone(store.get(99))


if __name__ == "__main__":
    unittest.main()
