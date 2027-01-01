# Keep this public TXT record while the Whistlebird account owns the
# biz-e.com domain property in Google Search Console.
resource "cloudflare_dns_record" "marketing_search_console" {
  zone_id = local.marketing_redirects.com.zone_id
  name    = "biz-e.com"
  type    = "TXT"
  content = jsonencode("google-site-verification=9A4gnyyn_00ClNDuc3s2cE_xV7MBgkriDXtfx40N8Ps")
  ttl     = 1
}
