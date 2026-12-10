from ml_inventory.adapters.mercadolivre.catalog import fetch_catalog
from ml_inventory.adapters.mercadolivre.client import MercadoLivreAPIError


def test_catalog_variations_and_partial_failure():
    class Client:
        def get_me(self):
            return {"id": 123}

        def list_seller_item_ids(self, seller_id):
            assert seller_id == "123"
            return ["MLB1", "MLB2", "MLB3"]

        def get_items_details(self, ids):
            return [
                {"id": "MLB1", "title": "Produto", "status": "active", "seller_custom_field": "PAI", "inventory_id": "PARENT", "variations": [{"id": 4, "attribute_combinations": [{"name": "Cor", "value_name": "Azul"}], "inventory_id": "VAR"}]},
                {"id": "MLB2", "title": "Outro", "status": "paused", "attributes": [{"id": "SELLER_SKU", "value_name": "SKU"}]},
            ]

    result = fetch_catalog(Client())
    assert result.failed_item_ids == ["MLB3"]
    first, second = result.rows
    assert (first.variation_id, first.sku, first.codigo_ml, first.description) == ("4", None, "VAR", "Cor: Azul")
    assert (second.variation_id, second.sku, second.codigo_ml, second.status) == (None, "SKU", None, "paused")


def test_failed_batch_does_not_prevent_later_batches():
    class Client:
        def get_me(self): return {"id": 1}
        def list_seller_item_ids(self, seller_id): return [str(i) for i in range(21)]
        def get_items_details(self, ids):
            if len(ids) == 20:
                raise MercadoLivreAPIError("falha")
            return [{"id": ids[0]}]
    result = fetch_catalog(Client())
    assert result.failed_item_ids == [str(i) for i in range(20)]
    assert result.rows[0].item_id == "20"
