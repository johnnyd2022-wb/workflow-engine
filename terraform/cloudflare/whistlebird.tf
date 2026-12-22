# The older whistlebird.co.nz Access applications, brought in from the dashboard with their settings
# as they were, except that each now accepts Google only and uses shared policies. With no login method named, Cloudflare
# accepts every one in the account, including any added later. This manages the
# applications and which policies they use. Their DNS records stay in the dashboard.
# The tunnel module routes all of them except crm.whistlebird.co.nz.
locals {
  google_login = "d64aecc5-00f5-439f-a87a-ce249fe4c347" # as in ../modules/cloudflare-tunnel

  # Shared policies only. RDP and the test inventory had old app-only ones, which Cloudflare says to
  # replace with a shared policy; whistlebird_founders lets in the same group.
  whistlebird_policies = {
    founder_week = "2e0d4295-7065-4599-b62a-7dea874b1c13" # the tunnel module's own
    founders     = cloudflare_zero_trust_access_policy.whistlebird_founders.id
    playwright   = "002dca6c-78a4-480a-b95e-ebccc574bc13" # dashboard: a service token, for browser tests
  }

  whistlebird_apps = {
    "access.whistlebird.co.nz" = {
      id = "789b9be6-d3f9-438b-93b4-f3d4d07b0f32", name = "RDP", session = "24h", policies = ["founders"]
    }
    "crm.whistlebird.co.nz" = {
      id = "b1eb9396-fc15-40be-9017-13a3b4b56b0a", name = "crm", session = "24h", policies = ["founder_week"]
    }
    "test-inventory.whistlebird.co.nz" = {
      id       = "3bc1ea52-16d3-40a9-a7fe-433cf993ff2b", name = "Whistlebird Test Inventory", session = "12h"
      policies = ["founders", "playwright"]
    }
    "test-inventory.whistlebird.co.nz/crm" = {
      id       = "3e182c40-7477-455a-ba4b-9c089b660c6c", name = "crm test", session = "24h"
      policies = ["founder_week", "playwright"]
    }
  }
}

# No session_duration, so each application keeps its own; Founder access would stretch them to a week.
resource "cloudflare_zero_trust_access_policy" "whistlebird_founders" {
  account_id = var.account_id
  name       = "Founder access (app's own session)"
  decision   = "allow"
  include    = [{ group = { id = "1ddc91a4-287b-488c-8d7e-529479a9ea64" } }] # the founders group, as in the module
}

import {
  for_each = local.whistlebird_apps
  to       = cloudflare_zero_trust_access_application.whistlebird[each.key]
  id       = "accounts/${var.account_id}/${each.value.id}"
}

resource "cloudflare_zero_trust_access_application" "whistlebird" {
  for_each = local.whistlebird_apps

  account_id                 = var.account_id
  name                       = each.value.name
  type                       = "self_hosted"
  domain                     = each.key
  destinations               = [{ type = "public", uri = each.key }]
  session_duration           = each.value.session
  allowed_idps               = [local.google_login]
  auto_redirect_to_identity  = false
  app_launcher_visible       = true
  http_only_cookie_attribute = true
  enable_binding_cookie      = false
  options_preflight_bypass   = false
  policies                   = [for i, name in each.value.policies : { id = local.whistlebird_policies[name], precedence = i + 1 }]

  lifecycle {
    prevent_destroy = true # without its application, the site has no sign-in in front of it
  }
}
