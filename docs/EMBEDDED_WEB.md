# Журнал и редактор в процессе бота

Один экземпляр бота обслуживает Telegram, MAX и оба API. Для test и prod
нужны разные порты, каталоги статики, токены и БД. Настройки не меняют
схему SQLite. На резервном узле не запускайте второй polling с тем же токеном.

## Переключение одного окружения

1. Установите релиз с функцией `bot.report_server.bot_web`. До перехода
   оставьте прежнюю веб-службу и не задавайте `REMINDER_REPORT_PORT`.
   Сохраните конфигурацию nginx и systemd. Уточните адрес `proxy_pass`
   действующего блока `/reports/` и пользователя бота.
2. В окне обслуживания отключите автозапуск отдельной службы
   `reminderbot-report-<окружение>.service` и остановите её. Проверьте,
   что порт освободился и что других зависимостей, запускающих эту службу,
   нет. До перезапуска бота страницы временно недоступны.
3. Оставьте существующий `REMINDER_REPORT_URL`. В файле настроек бота
   или в drop-in systemd для **бота** задайте локальный порт, совпадающий
   с nginx. Файл настроек имеет приоритет. Пример для prod при порте 8096

   ```ini
   [Service]
   Environment=REMINDER_REPORT_PORT=8096
   ```

4. После изменения systemd выполните `systemctl daemon-reload`. Перезапустите
   только выбранного бота. Проверьте через `sudo ss -ltnp`, что порт слушает
   исключительно 127.0.0.1, а PID совпадает с MainPID службы бота.
   Отдельная веб-служба должна оставаться выключенной. При ошибке привязки
   порта бот продолжит работать и скроет кнопки веб-интерфейсов в новых меню.
5. Проверьте локальный API и внешний HTTPS. Оба GET должны вернуть 200,
   оба POST без подписи должны вернуть 403. Повторите с публичным URL
   вместо локального, сохранив проверку сертификата.

   ```bash
   base=http://127.0.0.1:8096/reports
   curl -sS -o /dev/null -w '%{http_code}\n' "$base/"
   curl -sS -o /dev/null -w '%{http_code}\n' "$base/editor"
   curl -sS -o /dev/null -w '%{http_code}\n' -X POST "$base/api"
   curl -sS -o /dev/null -w '%{http_code}\n' -H 'Content-Type: application/json' -d '{}' "$base/editor-api"
   ```

6. Из Telegram проверьте /start, журнал суперадминистратора и открытие
   графика администратором служения. На test проверьте сохранение черновика.
   Сравните память после прогрева и под нагрузкой. Не запускайте одновременно
   установщик прежней отдельной службы.

## Раздача статики через nginx

Существующий прокси всего `/reports/` продолжит работать. Для прямой раздачи
через nginx при каждой выкладке подготовьте отдельный доступный nginx каталог
с шестью файлами из `bot/report_assets` того же релиза. Копируйте только
`index.html`, `editor.html`, `report.js`, `editor.js`, `report.css`, `editor.css`.
Не открывайте nginx доступ к рабочему каталогу бота. В примере
`/var/www/reminderbot-prod/current` — ссылка на подготовленный каталог.
Переключайте её атомарно вместе с релизом и возвращайте при откате.
Если автоматическое обновление статики не настроено, оставьте проксирование
всего пути, чтобы страницы и API обновлялись одновременно.

В HTTPS-блоке соответствующего окружения замените прежний `location ^~ /reports/`
следующим блоком. Сохраните действующие заголовки защиты сервера, включая HSTS,
если он задан на уровне server и требует повторения в location.

```nginx
location ^~ /reports/ {
    access_log off;
    client_max_body_size 128k;
    add_header Cache-Control "no-store" always;
    add_header Referrer-Policy "no-referrer" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Content-Security-Policy "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors https://web.telegram.org https://*.telegram.org" always;

    location = /reports/ {
        default_type text/html;
        root /var/www/reminderbot-prod/current;
        try_files /index.html =404;
    }
    location = /reports/editor {
        default_type text/html;
        alias /var/www/reminderbot-prod/current/editor.html;
    }
    location ~ ^/reports/((?:editor|report)\.(?:css|js))$ {
        types { text/css css; application/javascript js; }
        alias /var/www/reminderbot-prod/current/$1;
    }
    location ~ "^/reports/(?:editor-api|api(?:/forecast|/[1-9][0-9]{0,17}/body)?)$" {
        proxy_pass http://127.0.0.1:8096;
        proxy_set_header Host $host;
        proxy_cache off;
        proxy_buffering off;
        proxy_read_timeout 15s;
    }
    location ~ ^/reports/ { return 404; }
}
```

Перед применением выполните `nginx -t`, затем reload и повторите проверку
HTTPS, включая типы файлов CSS и JS. Не включайте запись тел запросов,
заголовков авторизации и ответов API в журналы.

При прямой раздаче статики добавьте `/reports/api/forecast` в список
проксируемых маршрутов перед обновлением журнала. После установки POST
без данных Telegram должен вернуть 403. Ответ 404 означает, что запрос
не попал в новый обработчик. При проксировании всего `/reports/`
дополнительное правило не требуется.

## Откат

Если меняли nginx, верните предыдущий блок и выполните
`sudo nginx -t && sudo systemctl reload nginx`. При ошибке исправьте конфигурацию
и повторите проверку и загрузку до перехода к следующим шагам.

Уберите только
`REMINDER_REPORT_PORT`, сохраните публичный URL. Перечитайте настройки
systemd и перезапустите бота. Убедитесь, что локальный порт свободен,
затем верните автозапуск и запустите прежнюю веб-службу. Проверьте оба
интерфейса по HTTPS и в Telegram. Восстанавливать БД для смены режима не нужно.
