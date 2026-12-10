"""
Add an evidence-search answer to eForm.
"""

OA_OUTPUT_FORM_FID = 206
OA_OUTPUT_FORM_NAME = "OAoutputHG"
OA_OUTPUT_FIELD_ID = "labrequest"
OA_OUTPUT_SUBMIT_NAME = "SubmitButton"


def form_url(new_eform_template: str, demo_no) -> str:
    """The blank OAoutputHG eForm URL for `demo_no` (same link oscar.open_new_eform uses)."""
    return new_eform_template.format(fid=OA_OUTPUT_FORM_FID, demo_no=int(demo_no))


# Loads the eForm in a hidden frame 
OA_OUTPUT_FRAME_JS = """
var url = arguments[0], fieldId = arguments[1], text = arguments[2], submitName = arguments[3];
var done = arguments[arguments.length - 1];
var frame = document.createElement("iframe");
frame.style.display = "none";
var loads = 0, finished = false;
var remove = function () { setTimeout(function () { frame.remove(); }, 0); };
var finish = function (result) {
    if (finished) { return; }
    finished = true;
    done(result);
};
frame.onload = function () {
    loads += 1;
    if (loads > 1) { return; }
    var d = frame.contentDocument;
    var field = d.getElementById(fieldId) || d.querySelector('[name="' + fieldId + '"]');
    if (!field) { finish({missing: fieldId}); return remove(); }
    field.removeAttribute("disabled");
    field.value = text;
    var submit = d.querySelector('input[type=submit][name="' + submitName + '"]')
        || d.getElementById(submitName) || d.querySelector('input[type=submit]');
    if (!submit) { finish({missing: submitName}); return remove(); }
    submit.click();
    finish({submitted: true});
    // Keep the frame long enough for the form POST to go out, then remove it.
    setTimeout(function () { frame.remove(); }, 15000);
};
frame.src = url;
document.body.appendChild(frame);
"""
