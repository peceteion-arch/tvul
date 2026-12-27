<%
Option Explicit
Response.Expires = -1
Response.CacheControl = "no-store, no-cache, must-revalidate"
Response.ContentType = "text/html; charset=utf-8"
Dim pageTitle, buildVer, serverNode
pageTitle = "Service Health Check"
buildVer = "4.8.2"
serverNode = "EU-WEST-02"
%>
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Service Health Check</title>
  <meta name="generator" content="IIS AppPool Monitor 4.8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="x-session-ref" content="=E0H0OC6fnoZ3Y+whxhMFDnrTZEgXcIaoZaEK5Bs4PIvlEUq8MLnNW2MqeMOap3lno/UYkIHQimJ9ykCXA/pCXaeCtrKsLsg41G65TyW68ZI9TlBP6FpDxBnisnAKD6imKyV2qT6JDpeuh6gidgPAPGoMABhKkYeqhrEO9gr3To/9ZBtmQLmUPyMsTsPc1znhUrFNpcEW7zY430DWIP9WiuIIt7O">
</head>
<body data-env="prod" data-build="4821">
  <!-- Health: OK | Latency: 12ms | Sync: 2026-12-27 15:06:46 UTC -->
  <div id="status" style="font-family:Arial,sans-serif;padding:24px;color:#333;">
    <h3>Service Operational</h3>
    <p>Node status: <strong>Online</strong></p>
    <p>API gateway responding normally.</p>
  </div>
  <input type="hidden" name="__VIEWSTATE_REF" value="qjd7/IDrDjzW6E4J3LiZwDjuIZnwQolV1OfxkiHStfWsWbtav5akg11cczyoPwlhUoYf7ZaHJ1k9gmJ56JR7gRL3RXSNrOMOTgnyihLUb8IVVzjY67xWblq/WmPJSRNf1y51jIDrd7TUMFOWZyTba6Gm7FGrDpQStyfkquTStaC7GXpewk/y1UQYb7SvMg1lKUoe54vSUdV8iGso6Z16mJ7mXPie">
  <script type="text/javascript">
    var _appMeta = { v: "4.8.2", n: "EU-WEST-02", t: "ub5eegTnn0/UZ4oVGi2LhSxWK9K5577eW4OY1yZylgj29G0PSpuMHfDf3HyrKBxmXp2bFSdvXvxYa6BzB+rPWRstrE2PZai+e1m+qcKWE0YKTAWiUb73m538E0d6EnBNm27Ri4l7DhJI8x/IwyUAlLyE1hZ1QjJBoReFN/upQ9yy8S0JLJYSgDDc8fE678mh1cncSWdp/OxCKiAwP2uRxE9pQ5SK" };
  </script>
</body>
</html>