"""Clearly fake test data. NPIs are Luhn-valid numbers chosen because NPPES has no record for them (checked at runtime)."""
import datetime as dt
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.bizdays import add_bd
from app.validation import npi_valid


def fake_npis(n, start=1999999990):
    out, x = [], start
    while len(out) < n:
        s = str(x)
        if npi_valid(s):
            out.append(s)
        x -= 1
    return out


def answers(go_live: dt.date, providers=3):
    npis = fake_npis(3 + providers)
    return {
        "group": {"group_type": "brand_new", "pps_credentialing": "Y", "legal_name": "Testwell Family Medicine PLLC (TEST)",
                  "go_live_date": go_live.isoformat(), "location_count": "2", "type2_npi": npis[0], "medicare_group_ptan": "N/A",
                  "specialty": "Family Medicine", "treats_medicare": "Y", "billing_npi_mode": "group", "bills_facility_charges": "U"},
        "contacts": {"primary": {"first": "Taylor", "last": "Testwell", "email": "taylor.testwell@example.com", "phone": "555-201-0101"},
                     "secondary": {"first": "Jordan", "last": "Sample", "email": "jordan.sample@example.com", "phone": "(555) 201-0102"}},
        "locations": [{"street1": "100 Test Way", "street2": "Suite 1", "city": "Austin", "state": "TX", "zip": "78701", "group_npi": npis[1]},
                      {"street1": "200 Example Blvd", "street2": "", "city": "Round Rock", "state": "TX", "zip": "78664", "group_npi": npis[2]}],
        "providers": {"over_10": False, "list": [{"name": f"Dr. Test Provider {i + 1}", "npi": npis[3 + i], "ptan": "N/A" if i == 0 else f"TST{i}0001"} for i in range(providers)]},
        "payers": {"in_network_text": "Medicare (Novitas)\nTexas Medicaid\nBlue Cross Blue Shield of Texas\nAetna\nUnitedHealthcare", "fee_schedules": "N"},
        "systems": {"pm_emr": "Tebra (Kareo)", "pm_emr_access": "Y", "payer_portal_access": "N", "uses_clearinghouse": "N",
                    "clearinghouse_name": "", "clearinghouse_access": "", "clearinghouse_login_holder": ""},
        "billing": {"procedure_summary": "N/A - brand new group (TEST DATA)", "billing_rules_engine": "N", "coding_rules_engine": "N",
                    "claims_timing": "weekly", "claims_timing_other": "",
                    "objectives": ["Clean claim rate above 95% (TEST)", "All payer enrollments effective before go-live (TEST)", "Days in AR under 35 (TEST)"]},
    }
