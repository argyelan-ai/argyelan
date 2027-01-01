$ProgressPreference='SilentlyContinue'
$p=Get-Process -Id $N -ErrorAction SilentlyContinue
if(-not $p){'gone';exit 0}
try{$s=$p.StartTime.ToUniversalTime().Ticks}catch{'not ours';exit 0}
if($s -ne $T){'other';exit 0}
try{$p.Kill()}catch{}
if($p.WaitForExit(5000)){'ended';exit 0}
'not ended';exit 1
