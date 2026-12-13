(function () {
  "use strict";
  var forms = document.querySelectorAll("form[action^='/approve/']");
  var submitting = false;

  forms.forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (submitting) {
        event.preventDefault();
        return;
      }
      submitting = true;
      var buttons = document.querySelectorAll("form[action^='/approve/'] button[type='submit']");
      buttons.forEach(function (btn) {
        btn.disabled = true;
      });
      var activeBtn = form.querySelector("button[type='submit']");
      if (activeBtn) {
        activeBtn.textContent = "Emitiendo en Pey…";
      }
    });
  });
})();
