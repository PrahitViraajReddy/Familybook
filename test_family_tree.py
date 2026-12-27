"""Run with python -m unittest test_family_tree, without starting Streamlit."""
import ast
import sqlite3
from pathlib import Path
import unittest

# app.py starts the UI and database on import. Load only the graph definitions.
source = ast.parse(Path(__file__).with_name("app.py").read_text(encoding="utf-8"))
names = {"RELATION_GEN", "RELATION_ALIASES", "INVERSE_RELATION",
         "normalize_relation", "get_inverse_relation", "_build_family_graph"}
source.body = [n for n in source.body
               if (isinstance(n, ast.FunctionDef) and n.name in names)
               or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in names)
               or (isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") in names)]
app = {}
exec(compile(source, "app.py", "exec"), app)


class TreeTests(unittest.TestCase):
    def graph(self, *links, hops=5):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE users(id, full_name, dynasty_name, profile_photo, dob, gender,
                               current_city, occupation);
            INSERT INTO users(id, full_name) VALUES(1, 'Root');
            CREATE TABLE family_links(id, user_id, member_id, relation, member_name);
        """)
        db.executemany("INSERT INTO family_links VALUES(?,?,?,?, 'Sam')",
                       [(i, *link) for i, link in enumerate(links)])

        def query(sql, args):
            if "= ANY(%s)" in sql:
                owners, *rest = args
                sql = sql.replace("= ANY(%s)", "IN (" + ",".join("?" for _ in owners) + ")")
                args = [*owners, *rest]
            return [dict(row) for row in db.execute(sql.replace("%s", "?"), args)]

        app["q_all"] = query
        nodes, edges = app["_build_family_graph"](1, hops)
        return {n["id"]: n for n in nodes}, edges

    def test_manual(self):
        nodes, edges = self.graph((1, None, "Son"), (1, None, "Daughter"))
        self.assertEqual(set(nodes), {1, "manual:0", "manual:1"})
        self.assertEqual(sum(e["kind"] == "parent" for e in edges), 2)

    def test_extended(self):
        nodes, edges = self.graph((1, 2, "Brother's Wife"), (1, 3, "Maternal Grandmother"),
                                  (3, 1, "Grandson"), (1, 4, "Great-granddaughter"))
        self.assertEqual([nodes[i]["level"] for i in (2, 3, 4)], [0, -2, 3])
        self.assertEqual(len(edges), 3)
        self.assertTrue(all(e["kind"] == "relative" for e in edges))

    def test_indirect(self):
        nodes, _ = self.graph((1, 2, "Father"), (2, 3, "Mother"), (2, 4, "Daughter"),
                              (2, 5, "Brother"), (5, 6, "Son"))
        self.assertEqual([nodes[i]["relation"] for i in (3, 4, 6)],
                         ["Paternal Grandmother", "Sister", "Cousin"])

    def test_sibling_cycle(self):
        _, edges = self.graph((1, 2, "Brother"), (2, 1, "Sister"),
                              (1, 3, "Mother"), (3, 1, "Daughter"), (3, 2, "Son"))
        self.assertEqual(len(edges), 3)

    def test_depth(self):
        nodes, _ = self.graph((1, 2, "Mother"), (2, 3, "Father"), hops=1)
        self.assertEqual(set(nodes), {1, 2})

    def test_labels(self):
        self.assertEqual(app["get_inverse_relation"]("Sister", "Female"), "Sister")
        self.assertEqual(app["normalize_relation"]("brother's wife"), "Brother's Wife")

    def test_other_users_manual_entries_stay_private(self):
        nodes, _ = self.graph((1, 2, "Brother"), (2, None, "Son"))
        self.assertEqual(set(nodes), {1, 2})
