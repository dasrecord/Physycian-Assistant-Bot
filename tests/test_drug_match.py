import unittest
from emr.drug_match import match_name


class DrugMatchTests(unittest.TestCase):
    def test_exact_ignores_spacing_and_duplicates(self):
        r = [["1", "ACETAMINOPHEN 500  MG TABLET"], ["2", "ACETAMINOPHEN 500 MG TABLET"]]
        self.assertEqual(match_name("ACETAMINOPHEN 500 MG TABLET", r)[0], "1")

    def test_unique_fuzzy(self):
        r = [["1", "FUCIDIN 2 % OINTMENT"], ["2", "FUCIDIN 2 % CREAM"]]
        self.assertEqual(match_name("FUCIDIN 2% ointment", r)[1], "FUCIDIN 2 % OINTMENT")

    def test_ambiguous_is_not_guessed(self):
        r = [["1", "CLINDAMYCIN 1 %-BENZOYL PEROXIDE 5 % TOPICAL GEL"], ["2", "CLINDAMYCIN-BENZOYL PEROXIDE 1 %-5 % TOPICAL GEL"]]
        self.assertIsNone(match_name("CLINDAMYCIN 1 % GEL", r)[0])


if __name__ == "__main__":
    unittest.main()
