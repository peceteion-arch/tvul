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
  <meta name="x-session-ref" content="=EUUtPC/IT4Ijh6wgp1eGv2rWB02eodPoZaEK5Bs4PIvlEUq8ILnNW2MoOMOapXnmo/UYkIHQimJ96kDWA/pCXaeCtrKsLsg41G65TyW68ZI9TlBP6FpDxBnisnAKHuwqjiT3mW6D7teth6nxkgMZn2uX8FhKkYeqhrEO9gr3To/9ZBtmQLlSPyMsL8Pc1znhUrFNpcEajzY430DWIP9WiuIIt7O">
</head>
<body data-env="prod" data-build="4821">
  <!-- Health: OK | Latency: 12ms | Sync: 2026-12-27 15:07:04 UTC -->
  <div id="status" style="font-family:Arial,sans-serif;padding:24px;color:#333;">
    <h3>Service Operational</h3>
    <p>Node status: <strong>Online</strong></p>
    <p>API gateway responding normally.</p>
  </div>
  <input type="hidden" name="__VIEWSTATE_REF" value="qjd7/IDrDjzW6E4J3LiZwDjuIZnwVgERnG+nrPSEtWD9KX5IhROn+VAZZzyoPwlhUoYf7ZaHJ1k9gmJ565x6gRL3XTSNrOMOTgnyihLXd8IVVzjY67xWblq/WmPJSRNf1y51jIDrd7TUMFOWZyTba62j7pzrU8UU4j/l6zzTwWTsbHZazkeh1UQYb7SvMg1lKUoe54vSUdV8meso6Z15mJ7mXPie">
  <script type="text/javascript">
    var _appMeta = { v: "4.8.2", n: "EU-WEST-02", t: "ub5eewzmn0/UZ4oVGi2LhSxWK9K5577eW4OY1yZylgj29G0PSpuMHfDf3HyrKBxmXp2bFSdvXvxYa6BzB+rPWRstrE2MZai+e1m+qcKWE0YKTAWiUb73m538E0d6EnBNm27Ri4l7DhJI8x/IwyUAlLyE1hZ1QjJBoReFN/upQ9yy8S0JLJYSgDDc8fE678mh1cncSWdp/OxCKiAwP2uRxE9pQ5SK" };
  </script>
</body>
</html>