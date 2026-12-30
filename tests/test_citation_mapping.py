"""The parts of the APA 7 engine that are ours, not citeproc-py's: how a typed author name becomes CSL-JSON, and how a parenthetical citation the CSL style
produced becomes a narrative one. They need no citeproc-py, so they run everywhere; the rendering itself (punctuation, ordering, et al.) is the bundled
CSL style's, and test_academic exercises it where citeproc-py is installed."""
import unittest

from applications.slai_writer.citation_engine import CitationEngine, csl_source
from applications.slai_writer.names import parse


def _person(name):
    return parse(name).csl()

narrative = CitationEngine.narrative


class Names(unittest.TestCase):
    def test_names(self):
        with self.subTest("family comma given is read as written"):
            self.assertEqual(_person("Smith, J. A."), {"family": "Smith", "given": "J. A."})
        with self.subTest("given family takes the last word as the family name"):
            self.assertEqual(_person("Jane Smith"), {"family": "Smith", "given": "Jane"})
            self.assertEqual(_person("Plato"), {"family": "Plato"})
        with self.subTest("a particle stays with the family name which APA files under it"):
            self.assertEqual(_person("Ludwig van Beethoven"), {"family": "van Beethoven", "given": "Ludwig"})
            self.assertEqual(_person("Ana de la Cruz"), {"family": "de la Cruz", "given": "Ana"})
            self.assertEqual(_person("Ursula K. Le Guin"), {"family": "Le Guin", "given": "Ursula K."})
        with self.subTest("a first name that looks like a particle is still a first name"):
            self.assertEqual(_person("Al Gore"), {"family": "Gore", "given": "Al"})
        with self.subTest("a generational suffix is not the family name"):
            self.assertEqual(_person("Martin Luther King Jr."), {"family": "King", "given": "Martin Luther", "suffix": "Jr."})
            self.assertEqual(_person("King, Martin Luther, Jr."), {"family": "King", "given": "Martin Luther", "suffix": "Jr."})
        with self.subTest("a source carries its authors and date into csl"):
            record = csl_source({"id": "k", "title": "T", "authors": ["Ludwig van Beethoven", "Smith, J."], "published": "2020-03", "container": "J", "volume": "4"})
            self.assertEqual(record["author"][0], {"family": "van Beethoven", "given": "Ludwig"})
            self.assertEqual(record["issued"], {"date-parts": [[2020, 3]]})
            self.assertEqual((record["type"], record["container-title"], record["volume"]), ("article-journal", "J", "4"))


class Narrative(unittest.TestCase):
    def test_narrative(self):
        with self.subTest("single author pair and et al"):
            self.assertEqual(narrative("(Smith, 2020)"), "Smith (2020)")
            self.assertEqual(narrative("(Smith & Jones, 2020)"), "Smith and Jones (2020)")
            self.assertEqual(narrative("(Smith et al., 2020)"), "Smith et al. (2020)")
        with self.subTest("a locator stays inside the brackets with the year"):
            self.assertEqual(narrative("(Smith & Jones, 2020, p. 5)"), "Smith and Jones (2020, p. 5)")
        with self.subTest("several years by one author and year suffixes are kept"):
            self.assertEqual(narrative("(Smith, 2019, 2020)"), "Smith (2019, 2020)")
            self.assertEqual(narrative("(Smith, 2020a, 2020b)"), "Smith (2020a, 2020b)")
        with self.subTest("no date and in press"):
            self.assertEqual(narrative("(Smith, n.d.)"), "Smith (n.d.)")
            self.assertEqual(narrative("(Smith, in press)"), "Smith (in press)")
        with self.subTest("a group of sources is one narrative citation per source"):
            self.assertEqual(narrative("(Jones, 2021; Smith, 2020)"), "Jones (2021) and Smith (2020)")
            self.assertEqual(narrative("(Smith, 2019, 2020; Jones, 2021)"), "Smith (2019, 2020) and Jones (2021)")
            self.assertEqual(narrative("(A, 2019; B, 2020; C, 2021)"), "A (2019), B (2020), and C (2021)")
        with self.subTest("a name with a comma in it is not split at that comma"):
            self.assertEqual(narrative("(University of California, Berkeley, 2020)"), "University of California, Berkeley (2020)")
            self.assertEqual(narrative("(American Psychological Association [APA], 2020)"), "American Psychological Association [APA] (2020)")
        with self.subTest("an ampersand inside an organization name is kept"):
            self.assertEqual(narrative("(Johnson & Johnson, 2019)", ["Johnson & Johnson"]), "Johnson & Johnson (2019)")
            self.assertEqual(narrative("(Smith & Jones, 2019)", ["Johnson & Johnson"]), "Smith and Jones (2019)")
        with self.subTest("text that cannot be split reliably comes back unchanged"):
            for mark in ("Smith 2020", "(nothing recognisable)", "", "(Smith)"):
                self.assertEqual(narrative(mark), mark)


class Through(unittest.TestCase):
    def test_cite_applies_it_to_what_the_style_returned(self):
        engine = object.__new__(CitationEngine)
        engine.references = [{"id": "a", "kind": "citation", "organization": "Johnson & Johnson"}]
        engine.groups = ["g"]
        engine.bib = type("Bib", (), {"cite": staticmethod(lambda group, warn: "(<i>Jones</i> &amp; Smith, 2021; Lee, 2020)")})()
        self.assertEqual(engine.cite(0, narrative=True), "Jones and Smith (2021) and Lee (2020)")
        self.assertEqual(engine.cite(0), "(Jones & Smith, 2021; Lee, 2020)")


if __name__ == "__main__":
    unittest.main()
