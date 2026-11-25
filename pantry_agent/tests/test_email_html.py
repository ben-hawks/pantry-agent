from pantry_agent.sources.email_html import email_to_llm_text, embedded_json_payload, html_to_text

WALMART_LIKE = """<html><head><style>.x{color:red}</style></head><body>
<table><tr><td><img alt="Walmart logo" src="l.png"></td></tr>
<tr><td><a href="https://w-mt.co/track?x=1"><img alt="Marketside 5-Layer Dip, 16 oz" src="a.png"></a></td>
<td>Qty 2</td><td>$7.94</td></tr>
<tr><td><img alt="" src="spacer.gif"></td></tr></table>
<p>Order&nbsp;#2000147-09818151</p><script>track()</script></body></html>"""

COSTCO_LIKE = """<div>Your Order</div><!-- Start of context.source and payload -->
<!-- {&quot;orderNumber&quot;:&quot;1316631803&quot;,&quot;productListItems&quot;:[{&quot;productName&quot;:&quot;KS Eggs&quot;,&quot;quantity&quot;:1}]} -->
<!-- End of context.source and payload -->"""


def test_keeps_item_alt_text_and_drops_noise():
    t = html_to_text(WALMART_LIKE)
    assert "[item image: Marketside 5-Layer Dip, 16 oz] | Qty 2 | $7.94" in t
    assert "Walmart logo" not in t
    assert "w-mt.co" not in t and "color:red" not in t and "track()" not in t
    assert "Order #2000147-09818151" in t


def test_costco_embedded_payload():
    payload = embedded_json_payload(COSTCO_LIKE)
    assert payload and '"orderNumber":"1316631803"' in payload
    text = email_to_llm_text("Order completed", "costco", "2026-09-29", COSTCO_LIKE, None)
    assert "Embedded order data (JSON):" in text and "KS Eggs" in text
