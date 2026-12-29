"""python3 tools/rules_test.py"""
import os, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rules  # noqa: E402

CODE = '''// fn logic() { in a comment }

#[cfg(test)]
/// Doc.
mod web;

fn start(a: [u8; 2]) {
    let brace = "{ let x = 1; \\"";
    let raw = r#"let x = 1; " }"#;
    let c = '{';
    let x = Foo::<'static>::new(1,
        2,); // kept
    open(App { x, raw })
}

struct App {
    x: u8, // one
    raw: u8 // two
}
'''


class Rust(unittest.TestCase):
    def edit(self, **rule):
        rule["in"] = rule.pop("within", [])
        return rules.edit_rust(CODE, rule)

    def test_before_goes_above_attributes_and_comments(self):
        self.assertIn("mod new;\n#[cfg(test)]\n/// Doc.\nmod web;", self.edit(before="mod web;", insert="mod new;"))

    def test_after_goes_behind_the_whole_statement(self):
        out = self.edit(within=["fn start"], after="let x = Foo::<'static>::new(", insert="let y = x;")
        self.assertIn("        2,); // kept\n    let y = x;\n    open(", out)

    def test_spacing_and_trailing_commas_do_not_matter(self):
        self.assertIn("2,); // kept\n    done();\n", self.edit(after="let x=Foo::<'static>::new( 1 , 2 );", insert="done();"))

    def test_strings_and_comments_are_not_code(self):
        with self.assertRaisesRegex(rules.NoPlace, "not found"):
            self.edit(before="let x = 1;", insert="no")
        with self.assertRaisesRegex(rules.NoPlace, "not found"):
            self.edit(within=["fn logic"], at="end", insert="no")

    def test_twice_is_an_error(self):
        with self.assertRaisesRegex(rules.NoPlace, "found 2 times"):
            self.edit(within=["App {"], item="no")

    def test_items(self):
        self.assertIn("open(App { x, raw, y })", self.edit(within=["fn start", "App {"], item="y"))
        self.assertIn("    raw: u8, // two\n    y: u8,\n}", self.edit(within=["struct App"], item="y: u8"))
        self.assertIn("fn start(a: [u8; 2], b: u8) {", self.edit(within=["fn start("], item="b: u8"))

    def test_start_and_end(self):
        self.assertIn("[u8; 2]) {\n    first();\n", self.edit(within=["fn start"], at="start", insert="first();"))
        self.assertIn("    open(App { x, raw });\n    last();\n}", self.edit(within=["fn start"], at="end", insert="last();"))

    def test_first_place_that_is_found(self):
        self.assertIn("fn begin(", self.edit(replace=["fn missing", "fn start"], **{"with": "fn begin"}))


class Dependency(unittest.TestCase):
    TOML = "[dependencies]\na = \"1\"\n\n[target.'cfg(x)'.dependencies]\nb = \"1\"\n\n# lints\n[lints]\n"

    def add(self, line, table="target.'cfg(x)'.dependencies"):
        return rules.add_dependency(self.TOML, {"table": table, "line": line})

    def test_added_at_the_end_of_the_table(self):
        self.assertIn('b = "1"\nc = "1"\n\n# lints\n[lints]', self.add('c = "1"'))

    def test_a_crate_that_is_there_stays(self):
        self.assertEqual(self.add('a = "2"'), self.TOML)
        self.assertEqual(self.add('b = "2"'), self.TOML)

    def test_no_table(self):
        with self.assertRaisesRegex(rules.NoPlace, "no table"):
            self.add('c = "1"', "target.'cfg(y)'.dependencies")


class CraftLibs(unittest.TestCase):
    def commit(self, crates):
        with tempfile.TemporaryDirectory() as src:
            with open(os.path.join(src, "Cargo.toml"), "w") as f:
                f.write("[workspace.dependencies]\n" + crates)
            return rules.craft_libs_commit(src)

    def test_the_commit_most_crates_use(self):
        line = '%s = { git = "https://github.com/storytold/%s", rev = "%s" }\n'
        crates = [("a", "craft-libs", "1"), ("b", "craft-libs", "2"), ("c", "craft-libs", "2"), ("d", "x", "3"), ("e", "x", "3"), ("f", "x", "3")]
        self.assertEqual(self.commit("".join(line % crate for crate in crates)), "2")

    def test_a_release_without_it(self):
        with self.assertRaisesRegex(rules.NoPlace, "no commit"):
            self.commit('a = "1"\n')


class Lines(unittest.TestCase):
    def test_whole_lines_only(self):
        text = "  cp a b\ncp a b c\n"
        self.assertEqual(rules.edit_lines(text, {"after": "cp a b", "insert": "x"}), "  cp a b\n  x\ncp a b c\n")
        with self.assertRaises(rules.NoPlace):
            rules.edit_lines(text, {"after": "cp a", "insert": "x"})


if __name__ == "__main__":
    unittest.main()
