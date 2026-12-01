# Agente SUS

Bot administrativo de Discord para publicaciones inmediatas, edición de mensajes e inscripciones de eventos.

## Configuración relevante

- `DISCORD_TOKEN`: token del bot.
- `GUILD_ID`: servidor donde se sincronizan los comandos.
- `DATABASE_URL`: conexión PostgreSQL con TLS.
- `DB_HEARTBEAT_HOURS`: intervalo del heartbeat de PostgreSQL; por defecto, `12`.
- `SUPPORT_CHANNEL_ID`: ID del canal `#soporte` autorizado para `/eliminar_datos`.
- `STAFF_ROLES`: nombres de roles administrativos separados por comas.
- `POST_MAX_ATTACHMENTS`: máximo de adjuntos por `/post`; por defecto, `10`.
- `POST_MAX_FILE_MB`: máximo por archivo adjunto; por defecto, `25`.
- `POST_MAX_TOTAL_MB`: máximo de la suma de adjuntos; por defecto, `50`.

El bot utiliza interacciones y modales. No requiere los intents privilegiados
`MESSAGE_CONTENT`, `GUILD_MEMBERS` ni `GUILD_PRESENCES`.

## Base de datos y migraciones

El esquema vive en `migrations/`. `bot.py` ya no crea tablas al arrancar: solo
abre el pool de conexiones.

```bash
python scripts/migrate.py
```

El runner aplica solo los archivos pendientes, los registra en
`schema_migrations` y es idempotente. El `Procfile` ejecuta esa fase `release`
antes de iniciar el worker. La migración `0002` elimina la tabla obsoleta
`scheduled_posts` y la `0003` elimina `registros`.

Los índices de lectura se declaran en `0001_initial.sql`:
`event_registrations(guild_id, user_id)` y
`event_users(guild_id, updated_at)`.

El heartbeat reconstruye el pool después de dos comprobaciones fallidas y los
comandos responden con un aviso mientras la base no esté disponible.

## Publicaciones

`/post` abre un selector de canal y permite publicar de inmediato mediante un
modal con texto, adjuntos y un nombre de hilo opcional. Los adjuntos se
descargan en streaming a un directorio temporal con límites de tamaño; el bot
no los guarda en almacenamiento externo.

`/post_edit` permite reemplazar el contenido de una publicación ya enviada por
el bot. El sistema de publicaciones agendadas fue retirado.

Los thumbnails de eventos conservan sus URLs públicas actuales.

## Eventos

Al finalizar un evento, el bot genera la exportación `.xlsx` en un hilo de
ejecución aparte, publica la lista final en menos mensajes y retira los cargos
con concurrencia limitada. La exportación solo se adjunta a la respuesta
efímera del miembro autorizado antes de limpiar la lista activa.

## Eliminación de datos

`/eliminar_datos` permite que un usuario borre su perfil de eventos y sus
inscripciones activas desde el canal `#soporte`. La baja inicia un periodo de
enfriamiento y no elimina entradas de blacklist ni otros controles
administrativos justificados.

## Reportes semanales del staff

`/reporte_semanal_sus` abre un panel efimero de 120 segundos. Los roles
1241815781453594678 (Eventos), 1241815397964058684 (Feedback) y
1402112307324260495 (Reportes) pueden enviar un formulario por area y semana.
La semana es lunes-domingo BRT y se asigna por la fecha real de envio, no por
el texto ingresado. Solo se aceptan envios sabados y domingos. Gerencia
(1464644504903614629) omite roles de area y horario, pero no el limite semanal.
No hay reemplazo de reportes: los duplicados se rechazan por restriccion SQL.

Aplicar `python scripts/migrate.py` antes del worker; `0004_weekly_reports.sql`
crea tres tablas sin alterar las existentes. No hay variables nuevas ni intents
privilegiados adicionales. El Procfile declara la fase release, pero si el
alojamiento no la ejecuta debe aplicarse la migracion explicitamente.

Cada lunes 07:00 America/Sao_Paulo se exportan las semanas cerradas acumuladas
del mismo mes calendario de su domingo. Una semana cruzada se asigna completa
al mes del domingo. El limite de captura es lunes 00:00 BRT: los envios de
Gerencia realizados despues pertenecen a la nueva semana. Los registros
antiguos permanecen en DB hasta purga; no es una ventana movil de 31 dias.
Las entregas atrasadas se recuperan individualmente. Al habilitar el modulo
por primera vez se revisa el ultimo lunes vencido, sin reconstruir semanas
anteriores a la activacion. Sin registros acumulados se manda solo un aviso.

Destino: canal 1489642824818491563. Requiere Ver canal, Enviar mensajes,
Adjuntar archivos y Leer historial. Para notificar un rol no mencionable se
requiere permiso para mencionarlo; no se habilitan menciones generales en el
contenido. Mantener este canal privado para Gerencia/staff autorizado.

El worker duerme hasta la entrega y usa reintentos de 1 a 30 minutos ante
fallos. Usa un bloqueo PostgreSQL por servidor, recibos persistentes y una
referencia semanal para reconciliar envios interrumpidos. Si el historial
supera 100 mensajes sin encontrar la referencia, no reenvia: requiere revision
manual. No ofrece garantia absoluta de entrega unica frente a reintentos
internos de Discord, borrado de mensajes o interrupciones externas.

`/purgar_tablas_reportes` pide confirmacion a Gerencia y elimina los formularios
del servidor. No elimina el calendario/recibos tecnicos de entregas, para no
repetir envios, ni archivos publicados en Discord. No modifica otras tablas.

## Limpieza manual de publicaciones antiguas

`scripts/cleanup_scheduled_posts.py` sigue disponible para eliminar
`scheduled_posts` manualmente si hiciera falta. Normalmente no es necesario:
la migración `0002` ya lo hace en cada despliegue que la tenga pendiente.
