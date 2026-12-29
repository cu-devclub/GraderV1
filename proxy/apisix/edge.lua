-- Global rule (rewrite phase): http -> https redirect and the security deny rules.
-- ngx.var.uri is the decoded, normalised path, which is what nginx locations matched.
return function()
    local uri = ngx.var.uri

    if ngx.var.scheme == "http" then
        if ngx.re.find(uri, [[^/\.well-known/acme-challenge/]], "jo") then
            return
        end
        return ngx.redirect("https://" .. ngx.var.host .. ngx.var.request_uri, 301)
    end

    -- order matters: the first match wins
    local rules = {
        { [[/latest/meta-data]], "joi", 403 },
        { [[/\.(?!well-known)]], "jo", 403 },
        { [[\.(env|bak|config|sql|yaml|yml|json|lock)$]], "joi", 403 },
        { [[/(wp-admin|wp-login\.php|xmlrpc\.php)]], "joi", 444 },
        { [[/(phpmyadmin|myadmin|pma|dbadmin)]], "joi", 403 },
    }
    -- Grafana loads its translations and asset manifests as .json
    if ngx.re.find(uri, [[^/grafana/public/.*\.json$]], "jo") then
        return
    end
    for _, rule in ipairs(rules) do
        if ngx.re.find(uri, rule[1], rule[2]) then
            return ngx.exit(rule[3])
        end
    end
end
