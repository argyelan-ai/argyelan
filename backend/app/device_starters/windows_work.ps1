$ProgressPreference='SilentlyContinue'
$u=New-Object Text.UTF8Encoding $false
try{[Console]::OutputEncoding=$u}catch{}
$o=New-Object IO.StreamWriter([Console]::OpenStandardOutput(),$u);$o.AutoFlush=$true
try{if("$([Console]::In.ReadLine())" -notmatch '([A-Za-z0-9+/]+=*) (\d+)\.$' -or $matches[1].Length -ne $matches[2]){throw 'cut'};$s=$u.GetString([Convert]::FromBase64String($matches[1]))}catch{$o.WriteLine('The script did not arrive; nothing ran.');exit 121}
$c=0;$global:LASTEXITCODE=0
try{${function:Skript}=[ScriptBlock]::Create($s);Skript 2>&1|Out-String -Stream -Width 400|%{$o.WriteLine($_.TrimEnd())};$c=$LASTEXITCODE}catch{$o.WriteLine("$_");$c=1}
exit $c
