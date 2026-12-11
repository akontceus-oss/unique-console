// Кнопка «На экран „Домой“»: ставит иконку Юник-консоли на телефон или компьютер.
// Chrome / Android / Edge — системное окно установки; iPhone и iPad — подсказка
// (Safari не даёт сайтам ставить иконку сами). В уже установленной консоли кнопка скрыта.
(function () {
  var btns = document.querySelectorAll('[data-install]');
  if (!btns.length) return;
  var standalone = window.matchMedia('(display-mode: standalone), (display-mode: minimal-ui)').matches || navigator.standalone === true;
  if (standalone) return;

  var css = document.createElement('style');
  css.textContent =
    '.ph-install{display:inline-flex;align-items:center;gap:8px;font:inherit;font-size:14px;line-height:1;padding:9px 14px 9px 10px;border-radius:999px;border:0;background:#f0000d;color:#fff;cursor:pointer}' +
    '.ph-install:hover{background:#c8000b}.ph-install:focus-visible{outline:2px solid #2b2b30;outline-offset:2px}' +
    '.ph-install img{width:22px;height:22px;border-radius:6px;display:block;box-shadow:0 0 0 2px #fff}' +
    '.ph-install-dlg{max-width:340px;border:0;border-radius:20px;padding:22px 22px 18px;color:#2b2b30;background:#fff;box-shadow:0 20px 60px rgba(0,0,0,.25);font:inherit}' +
    '.ph-install-dlg::backdrop{background:rgba(20,20,24,.45)}' +
    '.ph-install-dlg h2{margin:0 0 10px;font-size:18px;font-weight:600}.ph-install-dlg ol{margin:0 0 16px;padding-left:20px;line-height:1.5;font-size:15px}' +
    '.ph-install-dlg button{font:inherit;padding:10px 16px;border-radius:999px;border:0;background:#2b2b30;color:#fff;cursor:pointer}';
  document.head.appendChild(css);

  var ua = navigator.userAgent;
  var ios = /iPhone|iPad|iPod/.test(ua) || (ua.indexOf('Macintosh') > -1 && navigator.maxTouchPoints > 1);
  var deferred = null;

  window.addEventListener('beforeinstallprompt', function (e) { e.preventDefault(); deferred = e; });
  window.addEventListener('appinstalled', function () { btns.forEach(function (b) { b.hidden = true; }); });

  function help() {
    var d = document.getElementById('ph-install-dlg');
    if (!d) {
      d = document.createElement('dialog');
      d.id = 'ph-install-dlg';
      d.className = 'ph-install-dlg';
      d.innerHTML = ios
        ? '<h2>Иконка на экран «Домой»</h2><ol><li>Нажмите «Поделиться» внизу Safari (в Chrome — справа вверху).</li><li>Выберите «На экран „Домой“».</li><li>Нажмите «Добавить».</li></ol><button type="button">Понятно</button>'
        : '<h2>Иконка на рабочий стол</h2><ol><li>Откройте меню браузера (⋮ или ⋯).</li><li>Выберите «Установить приложение» или «Добавить на главный экран».</li></ol><button type="button">Понятно</button>';
      d.querySelector('button').addEventListener('click', function () { d.close(); });
      document.body.appendChild(d);
    }
    if (d.showModal) d.showModal(); else alert(d.textContent);
  }

  btns.forEach(function (b) {
    b.hidden = false;
    b.addEventListener('click', function () {
      if (deferred) {
        deferred.prompt();
        deferred.userChoice.finally(function () { deferred = null; });
      } else {
        help();
      }
    });
  });
})();
