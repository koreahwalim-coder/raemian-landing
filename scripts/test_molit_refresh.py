import datetime as dt
import unittest
from unittest.mock import Mock, patch
import urllib.error
import ssl
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
import molit_refresh as m

def item(**changes):
    fields=dict(aptNm="래미안포레스티지3단지",umdNm="온천동",jibun="1863",cdealType="",
        cdealDay="",excluUseAr="59.9818",dealYear="2026",dealMonth="12",dealDay="23",
        floor="2",dealAmount="47,770",sggCd="26260",contractType="신규",useRRRight="",
        deposit="40,000",monthlyRent="0")
    fields.update(changes)
    root=ET.Element("item")
    for k,v in fields.items(): ET.SubElement(root,k).text=v
    return root

class TestRefresh(unittest.TestCase):
    as_of=dt.date(2026,12,29)
    def test_sale(self):
        t=m.normalize(item(),"26260","sale",self.as_of)
        self.assertEqual(t.display(),("26.12.23","59㎡ [26], 2층","4억7,770만"))
    def test_cancel_is_excluded_separately(self):
        self.assertIsNone(m.normalize(item(cdealDay="20261022",cdealType="O"),"26260","sale",self.as_of))
        self.assertIsNotNone(m.normalize(item(),"26260","sale",self.as_of))
    def test_rent_and_renewal(self):
        t=m.normalize(item(excluUseAr="84.9849",floor="25",deposit="5,000",monthlyRent="195"),"26260","rent",self.as_of)
        self.assertEqual(t.display(),("26.12.23","84㎡ [35], 25층, 월세","5,000만/195만"))
        self.assertIsNone(m.normalize(item(contractType="갱신"),"26260","rent",self.as_of))
    def test_18_excluded(self):
        self.assertIsNone(m.normalize(item(excluUseAr="39.9318"),"26260","sale",self.as_of))
    def test_other_district(self):
        t=m.normalize(item(aptNm="래미안포레스티지1단지(장전동)",umdNm="장전동",jibun="752"),"26410","rent",self.as_of)
        self.assertIsNotNone(t)
    def test_no_guess(self):
        with self.assertRaises(m.VerificationError):
            m.normalize(item(jibun="1864"),"26260","sale",self.as_of)
    def test_incomplete_or_error(self):
        with self.assertRaises(m.VerificationError):
            m.decode_page("<response><header><resultCode>30</resultCode></header></response>")
        with self.assertRaises(m.VerificationError):
            m.decode_page("<response><header><resultCode>000</resultCode></header><body/></response>")
    def test_unknown_rental_block(self):
        date=self.as_of
        ts=[m.normalize(item(dealDay=str(i+1)), "26260","rent",date) for i in range(20)]
        u=m.normalize(item(dealDay="28",contractType=""),"26260","rent",date)
        with self.assertRaises(m.VerificationError):
            m.choose(ts+[u],[])
    def test_exact_duplicate_and_20_cap(self):
        ts=[m.normalize(item(dealDay=str(i+1)),"26260","sale",self.as_of) for i in range(21)]
        rows,_=m.choose(ts+[ts[-1]],[])
        self.assertEqual(len(rows),20)
        self.assertEqual(rows[0][0],"26.12.21")
    def test_transient_connection_recovery(self):
        response=Mock()
        response.__enter__=Mock(return_value=response)
        response.__exit__=Mock(return_value=False)
        response.read.return_value=b"<response><header><resultCode>000</resultCode></header><body><totalCount>0</totalCount></body></response>"
        failures=[urllib.error.URLError("sensitive test URL")] * 3
        with patch.object(m.urllib.request,"urlopen",side_effect=failures+[response]) as fetch, patch.object(m.time,"sleep") as sleep:
            self.assertEqual(m.fetch_page("dummy-key","26260","202612","sale",1),(0,[]))
            self.assertEqual(fetch.call_count,4)
            self.assertEqual([call.args[0] for call in sleep.call_args_list],[2,15,60])
    def test_retry_exhaustion_sanitized(self):
        with patch.object(m.urllib.request,"urlopen",side_effect=urllib.error.URLError("secret-value")) as fetch, patch.object(m.time,"sleep") as sleep:
            with self.assertRaises(m.VerificationError) as error:
                m.fetch_page("dummy-key","26260","202612","rent",1)
            self.assertEqual(fetch.call_count,5)
            self.assertEqual(sleep.call_count,4)
            self.assertNotIn("secret-value",str(error.exception))
    def test_nonretryable_denial_and_certificate(self):
        errors=[urllib.error.HTTPError("https://example.test/?secret=hidden",403,"Forbidden",None,None),
                urllib.error.URLError(ssl.SSLCertVerificationError("untrusted"))]
        for error in errors:
            with patch.object(m.urllib.request,"urlopen",side_effect=error) as fetch, patch.object(m.time,"sleep") as sleep:
                with self.assertRaises(m.VerificationError):
                    m.fetch_page("dummy-key","26260","202612","sale",1)
                self.assertEqual(fetch.call_count,1)
                sleep.assert_not_called()
    def test_html_preservation(self):
        rows=[(f"26.12.{i:02}","59㎡ [26], 2층",f"{i}만") for i in range(1,21)]
        fragment="<h3>최근 매매 실거래가(26.12.28 업데이트)</h3>\n        <table>\n<tr><th>거래일</th></tr>\n"+"".join(f'<tr><td>{d}</td><td>{s}</td><td class="price">{p}</td></tr>\n' for d,s,p in rows)+"</table>"
        html="<style>keep</style>"+fragment+"<div>추천 매물 · keep</div>"
        self.assertEqual(m.update_section(html,"sale",rows,self.as_of).replace("26.12.29 업데이트","26.12.28 업데이트"),html)
        changed=rows[:]
        changed[0]=("26.12.29","59㎡ [26], 2층","99만")
        new=m.update_section(html,"sale",changed,self.as_of)
        self.assertEqual(m.existing_rows(new,"sale"),changed)
        self.assertTrue(new.startswith("<style>keep</style>"))
        self.assertTrue(new.endswith("<div>추천 매물 · keep</div>"))

if __name__=="__main__": unittest.main()
