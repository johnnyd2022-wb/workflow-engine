mock_provider "cloudflare" {
  mock_data "cloudflare_dns_record" {
    defaults = { id = "cccccccccccccccccccccccccccccccc", content = "185.158.133.1" }
  }
}

override_resource {
  target = cloudflare_dns_record.marketing_www
}

variables {
  account_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  zone_id    = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}

run "marketing_redirects" {
  command = plan
  plan_options {
    target = [cloudflare_ruleset.marketing, cloudflare_dns_record.marketing_www]
  }

  assert {
    condition = (
      length(cloudflare_ruleset.marketing) == 2 &&
      cloudflare_ruleset.marketing["com"].rules[0].expression == "(http.host eq \"www.biz-e.com\")" &&
      cloudflare_ruleset.marketing["nz"].rules[0].expression == "(http.host in {\"biz-e.co.nz\" \"www.biz-e.co.nz\"})" &&
      cloudflare_ruleset.marketing["nz"].zone_id != cloudflare_ruleset.marketing["com"].zone_id
    )
    error_message = "Match only the three aliases, with one rule per zone."
  }

  assert {
    condition = alltrue([for rs in cloudflare_ruleset.marketing :
      rs.phase == "http_request_dynamic_redirect" && length(rs.rules) == 1 &&
      rs.rules[0].enabled && rs.rules[0].action == "redirect" &&
      rs.rules[0].action_parameters.from_value.status_code == 301 &&
      rs.rules[0].action_parameters.from_value.preserve_query_string &&
      rs.rules[0].action_parameters.from_value.target_url.expression == "concat(\"https://biz-e.com\", http.request.uri.path)"
    ])
    error_message = "Redirect once to the HTTPS apex with the original path and query."
  }

  assert {
    condition = (
      cloudflare_dns_record.marketing_www.name == "www.biz-e.com" &&
      cloudflare_dns_record.marketing_www.zone_id == cloudflare_ruleset.marketing["com"].zone_id &&
      cloudflare_dns_record.marketing_www.proxied && cloudflare_dns_record.marketing_www.content == "192.0.2.0"
    )
    error_message = "The www A record must be proxied and redirect-only."
  }
}

run "refuse_changed_origin" {
  command = plan
  plan_options {
    target = [cloudflare_dns_record.marketing_www]
  }
  override_data {
    target = data.cloudflare_dns_record.marketing_www
    values = { content = "203.0.113.7" }
  }
  expect_failures = [cloudflare_dns_record.marketing_www]
}
