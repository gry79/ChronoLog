/**
 * Passkey ceremonies. Options and errors travel as JSON; no inline script.
 */
(function () {
  "use strict";

  function b64ToBuf(value) {
    var b64 = String(value).replace(/-/g, "+").replace(/_/g, "/");
    while (b64.length % 4) b64 += "=";
    var bin = atob(b64);
    var bytes = new Uint8Array(bin.length);
    var i;
    for (i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes.buffer;
  }

  function bufToB64(buf) {
    var bytes = new Uint8Array(buf);
    var bin = "";
    var i;
    for (i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
  }

  function copy(obj) {
    var out = {};
    var key;
    for (key in obj) {
      if (Object.prototype.hasOwnProperty.call(obj, key)) out[key] = obj[key];
    }
    return out;
  }

  function decode(options) {
    var out = copy(options);
    out.challenge = b64ToBuf(options.challenge);
    if (options.user) {
      out.user = copy(options.user);
      out.user.id = b64ToBuf(options.user.id);
    }
    ["excludeCredentials", "allowCredentials"].forEach(function (name) {
      if (!options[name]) return;
      out[name] = options[name].map(function (cred) {
        var item = copy(cred);
        item.id = b64ToBuf(cred.id);
        return item;
      });
    });
    return out;
  }

  function credentialToJson(cred) {
    var response = cred.response;
    var json = {
      id: cred.id,
      rawId: bufToB64(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bufToB64(response.clientDataJSON),
      },
    };
    if (response.attestationObject) {
      json.response.attestationObject = bufToB64(response.attestationObject);
      if (typeof response.getTransports === "function") {
        json.response.transports = response.getTransports();
      }
    } else {
      json.response.authenticatorData = bufToB64(response.authenticatorData);
      json.response.signature = bufToB64(response.signature);
      if (response.userHandle) json.response.userHandle = bufToB64(response.userHandle);
    }
    if (cred.authenticatorAttachment) {
      json.authenticatorAttachment = cred.authenticatorAttachment;
    }
    return json;
  }

  function rootOf(el) {
    return el.closest("[data-passkey-root]") || document.body;
  }

  function showError(root, message) {
    var box = root.querySelector("[data-passkey-error]");
    if (!box) return;
    box.textContent = message;
    box.classList.remove("hidden");
  }

  function postJson(url, body, csrf) {
    var headers = {
      "Content-Type": "application/json",
      Accept: "application/json",
    };
    if (csrf) headers["X-CSRF-Token"] = csrf;
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: headers,
      body: JSON.stringify(body || {}),
    }).then(function (res) {
      return res.json().catch(function () {
        return {};
      }).then(function (data) {
        if (!res.ok) {
          var error = new Error((data && data.error) || tr("Die Anfrage ist fehlgeschlagen."));
          error.status = res.status;
          throw error;
        }
        return data;
      });
    });
  }

  function run(button) {
    var root = rootOf(button);
    var csrf = root.getAttribute("data-csrf") || "";
    var mode = button.getAttribute("data-passkey");
    var box = root.querySelector("[data-passkey-error]");
    if (box) box.classList.add("hidden");
    if (!window.PublicKeyCredential || !navigator.credentials) {
      showError(root, tr("Dieser Browser unterstützt keine Passkeys."));
      return;
    }
    button.disabled = true;
    postJson(button.getAttribute("data-options-url"), {}, csrf)
      .then(function (options) {
        if (options.redirect) {
          window.location.assign(options.redirect);
          return null;
        }
        var call = mode === "register" ? navigator.credentials.create : navigator.credentials.get;
        return call.call(navigator.credentials, { publicKey: decode(options) }).then(function (cred) {
          var payload = { credential: credentialToJson(cred) };
          if (mode === "register") {
            var input = document.getElementById(button.getAttribute("data-name-input") || "");
            payload.name = input ? input.value : "";
          }
          return postJson(button.getAttribute("data-verify-url"), payload, csrf);
        });
      })
      .then(function (result) {
        if (!result) return;
        if (result.redirect) window.location.assign(result.redirect);
        else window.location.reload();
      })
      .catch(function (err) {
        var message = tr("Die Passkey-Aktion wurde abgebrochen.");
        if (err && err.name !== "NotAllowedError" && err.message) message = err.message;
        showError(root, message);
        button.disabled = false;
      });
  }

  function tr(key) {
    var bag = window.CHRONOLOG_I18N || {};
    return Object.prototype.hasOwnProperty.call(bag, key) ? bag[key] : key;
  }

  document.addEventListener("click", function (e) {
    var button = e.target.closest("[data-passkey]");
    if (!button) return;
    e.preventDefault();
    run(button);
  });
})();
