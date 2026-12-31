# GitLab Pages already serves the verified apex biz-e.com. Only redirect the
# public aliases. The app and its Cloudflare Access configuration live elsewhere.
locals {
  marketing_redirects = {
    com = {
      zone_id    = "873e021ac56ab748b46893562363e5bb"
      expression = "(http.host eq \"www.biz-e.com\")"
    }
    nz = {
      zone_id    = "86ad5e6046e94f506fcebf66b9a47193"
      expression = "(http.host in {\"biz-e.co.nz\" \"www.biz-e.co.nz\"})"
    }
  }
}

# Each zone has one entry point for Single Redirects. Never import an existing
# ruleset here without first including all its other rules in the configuration.
resource "cloudflare_ruleset" "marketing" {
  for_each = local.marketing_redirects
  zone_id  = each.value.zone_id
  name     = "Marketing domain redirects"
  kind     = "zone"
  phase    = "http_request_dynamic_redirect"

  rules = [{
    ref         = "marketing_to_apex"
    description = "Send marketing aliases to https://biz-e.com"
    expression  = each.value.expression
    enabled     = true
    action      = "redirect"
    action_parameters = {
      from_value = {
        status_code           = 301
        preserve_query_string = true
        target_url = {
          expression = "concat(\"https://biz-e.com\", http.request.uri.path)"
        }
      }
    }
  }]
}

# Both NZ hosts are already proxied. Only www.biz-e.com still points directly
# to the previous host. Look up its existing A record so it changes in place.
data "cloudflare_dns_record" "marketing_www" {
  zone_id = local.marketing_redirects.com.zone_id
  filter = {
    name = { exact = "www.biz-e.com" }
    type = "A"
  }
}

import {
  to = cloudflare_dns_record.marketing_www
  id = "${local.marketing_redirects.com.zone_id}/${data.cloudflare_dns_record.marketing_www.id}"
}

resource "cloudflare_dns_record" "marketing_www" {
  zone_id = local.marketing_redirects.com.zone_id
  name    = "www.biz-e.com"
  type    = "A"
  content = "192.0.2.0" # Cloudflare's redirect-only placeholder, never an origin.
  proxied = true
  ttl     = 1

  depends_on = [cloudflare_ruleset.marketing["com"]]

  lifecycle {
    prevent_destroy = true
    ignore_changes  = [comment, tags]

    precondition {
      condition     = contains(["185.158.133.1", "192.0.2.0"], data.cloudflare_dns_record.marketing_www.content)
      error_message = "The www origin changed since the DNS check. Review it before switching to a redirect."
    }
  }
}
