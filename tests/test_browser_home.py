import unittest

from emr.browser_home import classify, mark_viewer

H = "https://clinic.kai-oscar.com/oscar"


class ClassifyTests(unittest.TestCase):
    def test_kinds(self):
        cases = {
            f"{H}/provider/providercontrol.jsp?year=2026": "home",
            f"{H}/provider/appointmentprovideradminday.jsp?year=2026": "home",
            "https://app.tiahealth.com/app/virtual/dashboard": "tia",
            f"{H}/lab/CA/ALL/labDisplay.jsp?segmentID=1": "closable",
            f"{H}/dms/showDocument.jsp?segmentID=1": "closable",
            f"{H}/demographic/demographiccontrol.jsp?demographic_no=1": "closable",
            "about:blank": "closable",
            f"{H}/oscarRx/choosePatient.do?demographicNo=1": "protected",
            f"{H}/oscarRx/ViewScript2.jsp": "protected",
            f"{H}/billing/CA/BC/billingBC.jsp": "protected",
            f"{H}/casemgmt/forward.jsp?action=view": "protected",
            f"{H}/oscarEncounter/IncomingEncounter.do?demographicNo=1": "protected",
            "https://example.org/something": "other",
        }
        for url, kind in cases.items():
            self.assertEqual(classify(url, "h0"), kind, url)

    def test_latest_viewer_kept_but_never_over_protected(self):
        mark_viewer("h1")
        self.assertEqual(classify(f"{H}/lab/CA/ALL/labDisplay.jsp", "h1"), "viewer")
        self.assertEqual(classify(f"{H}/lab/CA/ALL/labDisplay.jsp", "h2"), "closable")
        self.assertEqual(classify(f"{H}/oscarRx/ViewScript2.jsp", "h1"), "protected")


if __name__ == "__main__":
    unittest.main()
