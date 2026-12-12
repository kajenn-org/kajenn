"""An ordinary protected Gramlot page: ``main`` and its endpoints need ``WAREHOUSE``.

``adjustment_reasons`` declares its own rule, ``ADJUSTMENT``: it replaces the page
rule, so a user with only ``ADJUSTMENT`` may call it, and a user with only
``WAREHOUSE`` may not.
"""

from genro_bag import Bag
from gramlot import Page as BasePage, endpoint, source


class Page(BasePage):
    title = "Warehouse"

    stock = (("A-01", 12), ("B-07", 3))
    reasons = ("Inventory count", "Damaged goods")

    def pageAuthTags(self):
        return "WAREHOUSE"

    def main(self, root):
        pane = root.main(datapath="warehouse", class_="example-page stack")
        pane.h1("Warehouse")
        identity = self.request_identity
        facts = pane.formlet(columns=1)
        facts.div(identity.identity, lbl="User", id="warehouse-user")
        facts.div(identity.group or "—", lbl="Active group", id="warehouse-group")
        facts.div(", ".join(identity.tags), lbl="Tags", id="warehouse-tags")
        pane.dataSetter(".rows", Bag())
        pane.dataRpc("stock_rows", result_path=".rows", _init=True)
        grid = pane.frameGrid(storepath=".rows", rowMode="attributes", height="160px")
        struct = grid.grid.struct()
        struct.column("item", name="Item", width="120px")
        struct.column("pieces", name="Pieces", width="90px")
        reasons = pane.button("Adjustment reasons", id="warehouse-reasons")
        reasons.dataController(func="loadReasons")
        pane.p("^.reasons", id="warehouse-reasons-text")

    @endpoint
    def stock_rows(self, **kwargs):
        rows = Bag()
        for index, (item, pieces) in enumerate(self.stock):
            rows.set_item(f"r{index}", None, _attributes={"item": item, "pieces": pieces})
        return rows

    @endpoint(auth="ADJUSTMENT")
    def adjustment_reasons(self, **kwargs):
        return ", ".join(self.reasons)

    @source(auth="ADJUSTMENT")
    def adjustment_card(self, pane):
        pane.h2("Adjustment reasons")
        for reason in self.reasons:
            pane.p(reason)
