// Quick checks for the account forms. The server checks everything again: these only answer sooner, so they
// must never refuse what the server would take. ES5 and DOM level 1 only, for the old Symbian browsers.
//
// A form opts in with onsubmit="return checkForm(this)". Each field it checks has an id and any of these:
//   data-required="1"     must not be empty; shows #<id>_required
//   data-check="<name>"   must pass CHECKS[name]; shows #<id>_tip
//   data-match="<id>"     must equal that other field; shows #<id>_tip
// Every error is shown at once, and the marks of the fields that pass are hidden.

// accounts.EMAIL, tested on the address trimmed and lowercased as accounts.normalize_email() does. This copy
// also allows ` and ~ in the first character class, so it is never stricter than the server.
var EMAIL = /^(?:[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*|"(?:[\x01-\x08\x0b\x0c\x0e-\x1f\x21\x23-\x5b\x5d-\x7f]|\\[\x01-\x09\x0b\x0c\x0e-\x7f])*")@(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?|\[(?:(?:(2(5[0-5]|[0-4][0-9])|1[0-9][0-9]|[1-9]?[0-9]))\.){3}(?:(2(5[0-5]|[0-4][0-9])|1[0-9][0-9]|[1-9]?[0-9])|[a-z0-9-]*[a-z0-9]:(?:[\x01-\x08\x0b\x0c\x0e-\x1f\x21-\x5a\x53-\x7f]|\\[\x01-\x09\x0b\x0c\x0e-\x7f])+)\])$/;

var CHECKS = {
    username: function (value) { return /^[A-Za-z0-9]{7,}$/.test(value); },
    email: function (value) { return EMAIL.test(value.replace(/^\s+|\s+$/g, "").toLowerCase()); }
};

function showMark(id, shown) {
    var mark = document.getElementById(id);
    if (mark) {
        mark.style.display = shown ? "inline" : "none";
    }
}

function checkForm(form) {
    var ok = true;
    for (var i = 0; i < form.elements.length; i++) {
        var field = form.elements[i];
        var check = field.getAttribute("data-check");
        var match = field.getAttribute("data-match");
        var empty = field.getAttribute("data-required") && field.value === "";
        var wrong = !empty && ((check && !CHECKS[check](field.value)) ||
                               (match && field.value !== document.getElementById(match).value));
        showMark(field.id + "_required", empty);
        showMark(field.id + "_tip", wrong);
        if (empty || wrong) {
            ok = false;
        }
    }
    return ok;
}
