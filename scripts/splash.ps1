param([switch]$ValidateOnly, [switch]$SelfTest)

# Local_4gent Windows bootstrap splash (PowerShell + WPF, zero extra installs).
# The splash only drives the real stdlib/pip setup in setup_wizard.py. It never
# installs uv, downloads Python outside an explicit Yes click, or writes API
# keys to logs/status files. The key is passed to the setup worker only over
# that child process's stdin and is saved only to the gitignored .env.
$ErrorActionPreference = "Stop"
$script:ProjectRoot = Split-Path -Parent $PSScriptRoot
$script:VenvPython = Join-Path $script:ProjectRoot ".venv\Scripts\python.exe"

$FindPythonDefinition = @'
function Test-PythonExe {
    param([string]$Exe)
    if ([string]::IsNullOrWhiteSpace($Exe)) { return $false }
    $resolved = $Exe
    if (-not (Test-Path -LiteralPath $resolved)) {
        $cmd = Get-Command $resolved -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -eq $cmd -or -not $cmd.Source) { return $false }
        $resolved = $cmd.Source
    }
    if ($resolved -match "WindowsApps") { return $false }
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $resolved
        $psi.Arguments = '-c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)"'
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        if (-not $proc.WaitForExit(4000)) {
            try { $proc.Kill() } catch {}
            return $false
        }
        $code = $proc.ExitCode
        $proc.Dispose()
        return ($code -eq 0)
    } catch {
        return $false
    }
}

function Get-PythonFromLauncher {
    $launcher = Get-Command "py" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $launcher -or -not $launcher.Source) { return $null }
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $launcher.Source
        $psi.Arguments = '-3 -c "import sys; print(sys.executable)"'
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        $text = $proc.StandardOutput.ReadToEnd()
        if (-not $proc.WaitForExit(4000)) {
            try { $proc.Kill() } catch {}
            return $null
        }
        $code = $proc.ExitCode
        $proc.Dispose()
        if ($code -ne 0) { return $null }
        $line = ($text -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -First 1)
        if ($line) { return $line.Trim() }
    } catch {}
    return $null
}

function Find-PythonExe {
    param([string]$ProjectRoot)
    $candidates = New-Object System.Collections.ArrayList
    $venv = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venv) { [void]$candidates.Add($venv) }
    $roots = @()
    if ($env:LOCALAPPDATA) { $roots += (Join-Path $env:LOCALAPPDATA "Programs\Python") }
    if ($env:ProgramFiles) { $roots += (Join-Path $env:ProgramFiles "Python") }
    if (${env:ProgramFiles(x86)}) { $roots += (Join-Path ${env:ProgramFiles(x86)} "Python") }
    foreach ($root in $roots) {
        if (-not $root -or -not (Test-Path -LiteralPath $root)) { continue }
        $dirs = @(Get-ChildItem -LiteralPath $root -Directory -Filter "Python3*" -ErrorAction SilentlyContinue | Sort-Object Name -Descending)
        foreach ($dir in $dirs) { [void]$candidates.Add((Join-Path $dir.FullName "python.exe")) }
    }
    $fromLauncher = Get-PythonFromLauncher
    if ($fromLauncher) { [void]$candidates.Add($fromLauncher) }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd -and $cmd.Source -and ($cmd.Source -notmatch "WindowsApps")) {
            [void]$candidates.Add($cmd.Source)
        }
    }
    $seen = @{}
    foreach ($candidate in $candidates) {
        if (-not $candidate) { continue }
        $key = $candidate.ToLowerInvariant()
        if ($seen.ContainsKey($key)) { continue }
        $seen[$key] = $true
        if (Test-PythonExe -Exe $candidate) { return $candidate }
    }
    return $null
}
'@

$BackgroundHelpers = @'
function Invoke-StreamedProcess {
    param([string]$FilePath, [string]$Arguments, [string]$WorkingDirectory, [scriptblock]$OnLine)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.Arguments = $Arguments
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    try { $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
    try { $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8 } catch {}
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    try {
        if (-not $proc.Start()) {
            throw ("Could not start process: " + $FilePath)
        }
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        while (-not $proc.StandardOutput.EndOfStream) {
            $line = $proc.StandardOutput.ReadLine()
            if ($null -ne $line -and $line.Length -gt 0) { & $OnLine $line }
        }
        $proc.WaitForExit()
        try {
            $stderrText = $stderrTask.Result
            if (-not [string]::IsNullOrEmpty($stderrText)) {
                foreach ($raw in ($stderrText -split "`r?`n")) {
                    if ($raw.Length -gt 0) { & $OnLine ("stderr: " + $raw) }
                }
            }
        } catch {}
        return [int]$proc.ExitCode
    } finally {
        try { $proc.Dispose() } catch {}
    }
}
'@

if ($SelfTest) {
    $probe = [scriptblock]::Create($BackgroundHelpers)
    . $probe
    $lines = New-Object System.Collections.ArrayList
    $exitCode = Invoke-StreamedProcess -FilePath $env:ComSpec -Arguments '/d /c "echo self-test-line & echo self-test-error 1>&2 & exit /b 7"' -WorkingDirectory $script:ProjectRoot -OnLine {
        param($Line)
        [void]$lines.Add([string]$Line)
    }
    $joined = ($lines -join "`n")
    if ($exitCode -ne 7 -or $joined -notmatch "self-test-line" -or $joined -notmatch "stderr: self-test-error") {
        [Console]::Error.WriteLine(("splash-selftest-failed exit={0} lines={1}" -f $exitCode, $joined))
        exit 1
    }
    Write-Output ("splash-selftest-ok exit={0}" -f $exitCode)
    exit 0
}

$catalogPath = Join-Path $script:ProjectRoot "provider_catalog.json"
$logoPath = Join-Path $PSScriptRoot "splash_logo.json"
$providerData = Get-Content -LiteralPath $catalogPath -Raw -Encoding UTF8 | ConvertFrom-Json
$logoData = Get-Content -LiteralPath $logoPath -Raw -Encoding UTF8 | ConvertFrom-Json
$script:Providers = @($providerData.providers)
$script:LogoFrames = @($logoData.frames)
if ($script:Providers.Count -eq 0 -or $script:LogoFrames.Count -eq 0) {
    throw "Splash data files are missing or empty."
}

try {
    Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase
} catch {
    [Console]::Error.WriteLine("WPF is unavailable: " + $_.Exception.Message)
    exit 3
}

[xml]$Xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="LOCAL_4GENT" Width="540" SizeToContent="Height"
        WindowStyle="None" AllowsTransparency="True" Background="Transparent"
        WindowStartupLocation="CenterScreen" ResizeMode="NoResize" Topmost="True"
        FontFamily="Cascadia Mono, Consolas" UseLayoutRounding="True">
  <Window.Resources>
    <Style x:Key="DockButton" TargetType="Button">
      <Setter Property="Background" Value="#070B10"/>
      <Setter Property="BorderBrush" Value="#1B222C"/>
      <Setter Property="Foreground" Value="#8B949E"/>
      <Setter Property="FontFamily" Value="Cascadia Mono, Consolas"/>
      <Setter Property="FontSize" Value="11"/>
      <Setter Property="Padding" Value="10,5"/>
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="Button">
            <Border x:Name="Bd" Background="{TemplateBinding Background}"
                    BorderBrush="{TemplateBinding BorderBrush}" BorderThickness="1"
                    CornerRadius="6" Padding="{TemplateBinding Padding}">
              <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsMouseOver" Value="True">
                <Setter TargetName="Bd" Property="Background" Value="#0D1117"/>
                <Setter TargetName="Bd" Property="BorderBrush" Value="#30363D"/>
                <Setter Property="Foreground" Value="#E6EDF3"/>
              </Trigger>
              <Trigger Property="IsEnabled" Value="False">
                <Setter TargetName="Bd" Property="Opacity" Value="0.4"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="AccentButton" TargetType="Button" BasedOn="{StaticResource DockButton}">
      <Setter Property="Background" Value="#0A1416"/>
      <Setter Property="BorderBrush" Value="#2A4A48"/>
      <Setter Property="Foreground" Value="#4FD1C5"/>
      <Setter Property="FontSize" Value="12"/>
      <Setter Property="Padding" Value="13,6"/>
    </Style>
    <Style x:Key="DarkPassword" TargetType="PasswordBox">
      <Setter Property="Background" Value="#040609"/>
      <Setter Property="Foreground" Value="#E6EDF3"/>
      <Setter Property="BorderBrush" Value="#1B222C"/>
      <Setter Property="BorderThickness" Value="1"/>
      <Setter Property="Padding" Value="8,5"/>
      <Setter Property="FontFamily" Value="Cascadia Mono, Consolas"/>
      <Setter Property="FontSize" Value="12"/>
      <Setter Property="CaretBrush" Value="#4FD1C5"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="PasswordBox">
            <Border x:Name="Bd" Background="{TemplateBinding Background}"
                    BorderBrush="{TemplateBinding BorderBrush}" BorderThickness="{TemplateBinding BorderThickness}"
                    CornerRadius="6" Padding="{TemplateBinding Padding}">
              <ScrollViewer x:Name="PART_ContentHost" Focusable="False"
                            HorizontalScrollBarVisibility="Hidden" VerticalScrollBarVisibility="Hidden"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsKeyboardFocused" Value="True">
                <Setter TargetName="Bd" Property="BorderBrush" Value="#2A4A48"/>
              </Trigger>
              <Trigger Property="IsEnabled" Value="False">
                <Setter TargetName="Bd" Property="Opacity" Value="0.4"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="DarkText" TargetType="TextBox">
      <Setter Property="Background" Value="#040609"/>
      <Setter Property="Foreground" Value="#E6EDF3"/>
      <Setter Property="BorderBrush" Value="#1B222C"/>
      <Setter Property="BorderThickness" Value="1"/>
      <Setter Property="Padding" Value="8,5"/>
      <Setter Property="FontFamily" Value="Cascadia Mono, Consolas"/>
      <Setter Property="FontSize" Value="12"/>
      <Setter Property="CaretBrush" Value="#4FD1C5"/>
      <Setter Property="SelectionBrush" Value="#2A4A48"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="TextBox">
            <Border x:Name="Bd" Background="{TemplateBinding Background}"
                    BorderBrush="{TemplateBinding BorderBrush}" BorderThickness="{TemplateBinding BorderThickness}"
                    CornerRadius="6" Padding="{TemplateBinding Padding}">
              <ScrollViewer x:Name="PART_ContentHost" Focusable="False"
                            HorizontalScrollBarVisibility="Hidden" VerticalScrollBarVisibility="Hidden"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsKeyboardFocused" Value="True">
                <Setter TargetName="Bd" Property="BorderBrush" Value="#2A4A48"/>
              </Trigger>
              <Trigger Property="IsEnabled" Value="False">
                <Setter TargetName="Bd" Property="Opacity" Value="0.4"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="DarkComboItem" TargetType="ComboBoxItem">
      <Setter Property="Background" Value="#070B10"/>
      <Setter Property="Foreground" Value="#E6EDF3"/>
      <Setter Property="Padding" Value="9,6"/>
      <Setter Property="FontFamily" Value="Cascadia Mono, Consolas"/>
      <Setter Property="FontSize" Value="12"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="ComboBoxItem">
            <Border x:Name="Bd" Background="{TemplateBinding Background}" Padding="{TemplateBinding Padding}">
              <ContentPresenter/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsHighlighted" Value="True">
                <Setter TargetName="Bd" Property="Background" Value="#0D1117"/>
              </Trigger>
              <Trigger Property="IsSelected" Value="True">
                <Setter Property="Foreground" Value="#4FD1C5"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="DarkCombo" TargetType="ComboBox">
      <Setter Property="Foreground" Value="#E6EDF3"/>
      <Setter Property="Background" Value="#040609"/>
      <Setter Property="BorderBrush" Value="#1B222C"/>
      <Setter Property="FontFamily" Value="Cascadia Mono, Consolas"/>
      <Setter Property="FontSize" Value="12"/>
      <Setter Property="Height" Value="32"/>
      <Setter Property="ItemContainerStyle" Value="{StaticResource DarkComboItem}"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="ComboBox">
            <Grid>
              <ToggleButton x:Name="ToggleButton" Focusable="False" ClickMode="Press"
                            IsChecked="{Binding IsDropDownOpen, Mode=TwoWay, RelativeSource={RelativeSource TemplatedParent}}">
                <ToggleButton.Template>
                  <ControlTemplate TargetType="ToggleButton">
                    <Border x:Name="Bd" Background="#040609" BorderBrush="#1B222C"
                            BorderThickness="1" CornerRadius="6">
                      <Grid>
                        <Grid.ColumnDefinitions>
                          <ColumnDefinition/>
                          <ColumnDefinition Width="28"/>
                        </Grid.ColumnDefinitions>
                        <Path Grid.Column="1" Data="M 0 0 L 4 4 L 8 0" Stroke="#8B949E"
                              StrokeThickness="1.2" HorizontalAlignment="Center" VerticalAlignment="Center"/>
                      </Grid>
                    </Border>
                    <ControlTemplate.Triggers>
                      <Trigger Property="IsMouseOver" Value="True">
                        <Setter TargetName="Bd" Property="BorderBrush" Value="#30363D"/>
                      </Trigger>
                      <Trigger Property="IsChecked" Value="True">
                        <Setter TargetName="Bd" Property="BorderBrush" Value="#2A4A48"/>
                      </Trigger>
                    </ControlTemplate.Triggers>
                  </ControlTemplate>
                </ToggleButton.Template>
              </ToggleButton>
              <TextBlock Text="{Binding SelectedItem.Label, RelativeSource={RelativeSource TemplatedParent}}"
                         Foreground="#E6EDF3" Margin="10,0,30,0" VerticalAlignment="Center"
                         TextTrimming="CharacterEllipsis" IsHitTestVisible="False"/>
              <Popup x:Name="PART_Popup" AllowsTransparency="True" Focusable="False"
                     Placement="Bottom" PopupAnimation="Slide"
                     IsOpen="{TemplateBinding IsDropDownOpen}">
                <Border Background="#070B10" BorderBrush="#1B222C" BorderThickness="1"
                        CornerRadius="6" MinWidth="440" MaxHeight="310">
                  <ScrollViewer VerticalScrollBarVisibility="Auto">
                    <ItemsPresenter KeyboardNavigation.DirectionalNavigation="Contained"/>
                  </ScrollViewer>
                </Border>
              </Popup>
            </Grid>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
  </Window.Resources>

  <Border x:Name="RootCard" Background="#070B10" BorderBrush="#1B222C" BorderThickness="1"
          CornerRadius="11" Padding="18">
    <Grid>
      <Grid.RowDefinitions>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
      </Grid.RowDefinitions>

      <Grid x:Name="HeaderDrag" Grid.Row="0" Background="Transparent">
        <StackPanel Orientation="Horizontal" VerticalAlignment="Center">
          <Border x:Name="AccentBar" Width="2" Height="11" Background="#4FD1C5" Margin="0,0,8,0"/>
          <TextBlock Text="BOOTSTRAP" Foreground="#6E7681" FontSize="10"/>
        </StackPanel>
        <StackPanel Orientation="Horizontal" HorizontalAlignment="Right" VerticalAlignment="Center">
          <TextBlock Text="LOCAL_4GENT" Foreground="#6E7681" FontSize="10" Margin="0,0,10,0"/>
          <Button x:Name="BtnClose" Content="x" Style="{StaticResource DockButton}"
                  Padding="7,1" FontSize="11" ToolTip="Close"/>
        </StackPanel>
      </Grid>

      <Border x:Name="LogoBorder" Grid.Row="1" Background="#040609" BorderBrush="#161B22"
              BorderThickness="1" CornerRadius="6" Padding="10,8" Margin="0,10,0,0">
        <TextBlock x:Name="LogoBox" Foreground="#8CEAC4" FontFamily="Cascadia Mono, Consolas"
                   FontSize="9.5" LineHeight="9.5" LineStackingStrategy="BlockLineHeight"
                   HorizontalAlignment="Center" VerticalAlignment="Center"/>
      </Border>

      <Border Grid.Row="2" Background="#040609" BorderBrush="#161B22" BorderThickness="1"
              CornerRadius="6" Padding="12" Margin="0,10,0,0">
        <StackPanel>
          <TextBlock Text="MODEL PROVIDER" Foreground="#6E7681" FontSize="9"/>
          <ComboBox x:Name="ProviderBox" Style="{StaticResource DarkCombo}" Margin="0,5,0,0"
                    DisplayMemberPath="Label" MaxDropDownHeight="310"/>
          <Grid Margin="0,9,0,0">
            <TextBlock Text="API KEY" Foreground="#6E7681" FontSize="9"/>
            <TextBlock x:Name="KeyHint" Text="masked while typing"
                       Foreground="#6E7681" FontSize="10" HorizontalAlignment="Right"/>
          </Grid>
          <Grid Margin="0,5,0,0">
            <Grid.ColumnDefinitions>
              <ColumnDefinition Width="*"/>
              <ColumnDefinition Width="68"/>
            </Grid.ColumnDefinitions>
            <PasswordBox x:Name="KeyBox" Grid.Column="0" Style="{StaticResource DarkPassword}"
                         Height="32" PasswordChar="*"/>
            <TextBox x:Name="KeyPlain" Grid.Column="0" Style="{StaticResource DarkText}"
                     Height="32" Visibility="Collapsed"/>
            <Button x:Name="BtnEye" Grid.Column="1" Content="Show" Style="{StaticResource DockButton}"
                    Margin="7,0,0,0" Height="32"/>
          </Grid>
          <TextBlock x:Name="InlineError" Foreground="#F85149" FontSize="11"
                     TextWrapping="Wrap" Margin="0,6,0,0" Visibility="Collapsed"/>

          <Border x:Name="PromptPanel" Background="#140B0C" BorderBrush="#492324"
                  BorderThickness="1" CornerRadius="6" Padding="10" Margin="0,9,0,0"
                  Visibility="Collapsed">
            <StackPanel>
              <TextBlock x:Name="PromptText" Foreground="#E6EDF3" FontSize="11"
                         TextWrapping="Wrap"/>
              <StackPanel Orientation="Horizontal" Margin="0,8,0,0">
                <Button x:Name="BtnPythonYes" Content="Yes (Y) - install Python" Style="{StaticResource AccentButton}"
                        Margin="0,0,7,0"/>
                <Button x:Name="BtnPythonNo" Content="No (N)" Style="{StaticResource DockButton}"/>
                <Button x:Name="BtnPythonRetry" Content="Check again" Style="{StaticResource DockButton}"
                        Visibility="Collapsed"/>
              </StackPanel>
            </StackPanel>
          </Border>
        </StackPanel>
      </Border>

      <Grid Grid.Row="3" Margin="0,10,0,0">
        <StackPanel Orientation="Horizontal" HorizontalAlignment="Left" VerticalAlignment="Center">
          <TextBlock Text="First-run setup" Foreground="#6E7681" FontSize="10"/>
        </StackPanel>
        <StackPanel Orientation="Horizontal" HorizontalAlignment="Right">
          <Button x:Name="BtnDetails" Content="Details v" Style="{StaticResource DockButton}"
                  Margin="0,0,8,0"/>
          <Button x:Name="BtnInstall" Content="Install &amp; Continue" Style="{StaticResource AccentButton}"/>
        </StackPanel>
      </Grid>

      <Grid Grid.Row="4" Margin="0,12,0,0">
        <Grid.ColumnDefinitions>
          <ColumnDefinition Width="*"/>
          <ColumnDefinition Width="Auto"/>
        </Grid.ColumnDefinitions>
        <TextBlock x:Name="StatusText" Grid.Column="0" Foreground="#E6EDF3" FontSize="12"
                   TextTrimming="CharacterEllipsis" Text="Starting bootstrap..."/>
        <StackPanel x:Name="ErrorActions" Grid.Column="1" Orientation="Horizontal"
                    Visibility="Collapsed" Margin="8,0,0,0">
          <Button x:Name="BtnCopyLog" Content="Copy log" Style="{StaticResource DockButton}"
                  Padding="7,2" FontSize="10" Margin="0,0,6,0"/>
          <Button x:Name="BtnRetry" Content="Retry" Style="{StaticResource DockButton}"
                  Padding="7,2" FontSize="10"/>
        </StackPanel>
      </Grid>

      <TextBlock x:Name="TickerText" Grid.Row="5" Foreground="#6E7681" FontSize="11"
                 TextTrimming="CharacterEllipsis" Margin="0,3,0,0"
                 Text="checking this PC for Python 3.11 or newer"/>

      <Border x:Name="ProgressTrack" Grid.Row="6" Height="2" Background="#161B22"
              CornerRadius="1" Margin="0,10,0,0">
        <Border x:Name="ProgressFill" Height="2" Width="0" HorizontalAlignment="Left"
                Background="#4FD1C5" CornerRadius="1"/>
      </Border>

      <Border x:Name="DetailsPanel" Grid.Row="7" Background="#040609" BorderBrush="#161B22"
              BorderThickness="1" CornerRadius="6" Padding="8" Margin="0,10,0,0"
              Visibility="Collapsed">
        <TextBox x:Name="DetailsBox" IsReadOnly="True" Background="Transparent"
                 BorderThickness="0" Foreground="#8B949E" FontFamily="Cascadia Mono, Consolas"
                 FontSize="10.5" Height="148" TextWrapping="NoWrap" AcceptsReturn="True"
                 VerticalScrollBarVisibility="Auto" HorizontalScrollBarVisibility="Auto"/>
      </Border>
    </Grid>
  </Border>
</Window>
'@

$Window = $null
try {
    $reader = New-Object System.Xml.XmlNodeReader $Xaml
    $Window = [Windows.Markup.XamlReader]::Load($reader)
} catch {
    [Console]::Error.WriteLine("Could not load splash UI: " + $_.Exception.Message)
    exit 3
}

$LogoBox = $Window.FindName("LogoBox")
$StatusText = $Window.FindName("StatusText")
$TickerText = $Window.FindName("TickerText")
$ProgressTrack = $Window.FindName("ProgressTrack")
$ProgressFill = $Window.FindName("ProgressFill")
$AccentBar = $Window.FindName("AccentBar")
$BtnClose = $Window.FindName("BtnClose")
$ProviderBox = $Window.FindName("ProviderBox")
$KeyBox = $Window.FindName("KeyBox")
$KeyPlain = $Window.FindName("KeyPlain")
$KeyHint = $Window.FindName("KeyHint")
$BtnEye = $Window.FindName("BtnEye")
$InlineError = $Window.FindName("InlineError")
$PromptPanel = $Window.FindName("PromptPanel")
$PromptText = $Window.FindName("PromptText")
$BtnPythonYes = $Window.FindName("BtnPythonYes")
$BtnPythonNo = $Window.FindName("BtnPythonNo")
$BtnPythonRetry = $Window.FindName("BtnPythonRetry")
$BtnDetails = $Window.FindName("BtnDetails")
$BtnInstall = $Window.FindName("BtnInstall")
$BtnCopyLog = $Window.FindName("BtnCopyLog")
$BtnRetry = $Window.FindName("BtnRetry")
$ErrorActions = $Window.FindName("ErrorActions")
$DetailsPanel = $Window.FindName("DetailsPanel")
$DetailsBox = $Window.FindName("DetailsBox")
$HeaderDrag = $Window.FindName("HeaderDrag")
$LogoBorder = $Window.FindName("LogoBorder")

$script:Sync = [hashtable]::Synchronized(@{
    Status = "Starting bootstrap..."
    Ticker = "checking this PC for Python 3.11 or newer"
    Pct = 2
    IsError = $false
    Error = ""
    Running = $true
    Done = $false
    NeedPython = $false
    PythonReady = $false
    PythonPath = ""
    PromptVisible = $false
    PromptMode = "ready"
    PromptMessage = ""
    Logs = [System.Collections.ArrayList]::Synchronized((New-Object System.Collections.ArrayList))
})
$script:ActiveJob = $null
$script:LogIndex = 0
$script:AnimTick = 0
$script:UiReady = $false
$script:KeyVisible = $false
$script:SyncingKey = $false
$script:DoneSince = $null
$script:ErrorAutoExpanded = $false
$script:LastStatus = ""
$script:LastTicker = ""
$script:LastPct = -1
$script:LastPromptMode = ""
$script:LastPromptMessage = ""
$script:DetectingDone = $false
$script:LastProviderSlug = ""

$brushConverter = New-Object System.Windows.Media.BrushConverter
$script:BrushBase = $brushConverter.ConvertFromString("#8CEAC4")
$script:BrushAccent = $brushConverter.ConvertFromString("#4FD1C5")
$script:BrushHero = $brushConverter.ConvertFromString("#E6FFF7")
$script:BrushError = $brushConverter.ConvertFromString("#F85149")
$script:BrushErrorHero = $brushConverter.ConvertFromString("#FF9B95")
$script:BrushTrack = $brushConverter.ConvertFromString("#161B22")
$script:BrushMuted = $brushConverter.ConvertFromString("#6E7681")
$script:BrushText = $brushConverter.ConvertFromString("#E6EDF3")

function Show-LogoFrame {
    param([int]$Index)
    if ($script:LogoFrames.Count -eq 0) { return }
    $frame = $script:LogoFrames[$Index % $script:LogoFrames.Count]
    $accent = $script:BrushAccent
    $hero = $script:BrushHero
    if ([bool]$script:Sync.IsError) {
        $accent = $script:BrushError
        $hero = $script:BrushErrorHero
    }
    $script:LogoBox.Inlines.Clear()
    for ($r = 0; $r -lt $frame.Count; $r++) {
        $line = $frame[$r]
        foreach ($seg in $line) {
            $run = New-Object System.Windows.Documents.Run -ArgumentList ([string]$seg.text)
            switch ([string]$seg.color) {
                "accent" { $run.Foreground = $accent }
                "hero" { $run.Foreground = $hero }
                default { $run.Foreground = $script:BrushBase }
            }
            [void]$script:LogoBox.Inlines.Add($run)
        }
        if ($r -lt ($frame.Count - 1)) {
            [void]$script:LogoBox.Inlines.Add((New-Object System.Windows.Documents.LineBreak))
        }
    }
}

function Set-DetailsOpen {
    param([bool]$Open)
    if ($Open) {
        $script:DetailsPanel.Visibility = [System.Windows.Visibility]::Visible
        $script:BtnDetails.Content = "Hide details ^"
        $script:DetailsBox.ScrollToEnd()
    } else {
        $script:DetailsPanel.Visibility = [System.Windows.Visibility]::Collapsed
        $script:BtnDetails.Content = "Details v"
    }
}

function Complete-BackgroundAction {
    if ($null -eq $script:ActiveJob) { return }
    if (-not $script:ActiveJob.Handle.IsCompleted) { return }
    try { [void]$script:ActiveJob.PS.EndInvoke($script:ActiveJob.Handle) } catch {}
    try { $script:ActiveJob.PS.Dispose() } catch {}
    try {
        $script:ActiveJob.Runspace.Close()
        $script:ActiveJob.Runspace.Dispose()
    } catch {}
    $script:ActiveJob = $null
}

function Start-BackgroundAction {
    param([string]$Code, [object[]]$ActionArgs)
    Complete-BackgroundAction
    $runspace = [runspacefactory]::CreateRunspace()
    $runspace.Open()
    $ps = [powershell]::Create()
    $ps.Runspace = $runspace
    [void]$ps.AddScript($Code)
    foreach ($arg in @($ActionArgs)) { [void]$ps.AddArgument($arg) }
    $handle = $ps.BeginInvoke()
    $script:ActiveJob = [pscustomobject]@{
        PS = $ps
        Handle = $handle
        Runspace = $runspace
    }
}

function Clear-KeyFields {
    $script:SyncingKey = $true
    try {
        $script:KeyBox.Password = ""
        $script:KeyPlain.Text = ""
    } finally {
        $script:SyncingKey = $false
    }
}

function Write-InlineError {
    param([string]$Message)
    if ([string]::IsNullOrEmpty($Message)) {
        $script:InlineError.Visibility = [System.Windows.Visibility]::Collapsed
        $script:InlineError.Text = ""
    } else {
        $script:InlineError.Text = $Message
        $script:InlineError.Visibility = [System.Windows.Visibility]::Visible
    }
}

function Show-ProviderPrompt {
    param([string]$Mode, [string]$Message)
    $script:PromptPanel.Visibility = [System.Windows.Visibility]::Visible
    $script:PromptText.Text = $Message
    if ($Mode -eq "ask") {
        $script:BtnPythonYes.Visibility = [System.Windows.Visibility]::Visible
        $script:BtnPythonNo.Visibility = [System.Windows.Visibility]::Visible
        $script:BtnPythonRetry.Visibility = [System.Windows.Visibility]::Collapsed
    } elseif ($Mode -eq "manual") {
        $script:BtnPythonYes.Visibility = [System.Windows.Visibility]::Collapsed
        $script:BtnPythonNo.Visibility = [System.Windows.Visibility]::Collapsed
        $script:BtnPythonRetry.Visibility = [System.Windows.Visibility]::Visible
    } else {
        $script:BtnPythonYes.Visibility = [System.Windows.Visibility]::Collapsed
        $script:BtnPythonNo.Visibility = [System.Windows.Visibility]::Collapsed
        $script:BtnPythonRetry.Visibility = [System.Windows.Visibility]::Collapsed
    }
}

function Start-PythonRetry {
    if ([bool]$script:Sync.Running) { return }
    $script:Sync.IsError = $false
    $script:Sync.Error = ""
    $script:Sync.Done = $false
    $script:Sync.Running = $true
    $script:Sync.PythonReady = $false
    $script:Sync.PromptVisible = $true
    $script:Sync.PromptMode = "installing"
    $script:Sync.PromptMessage = "Checking for Python 3.11 or newer..."
    $script:Sync.Status = "Checking for Python 3.11 or newer"
    $script:Sync.Ticker = "looking in PATH and standard install folders"
    $script:Sync.Pct = 6
    [void]$script:Sync.Logs.Add("[bootstrap] checking again for Python 3.11 or newer")
    Start-BackgroundAction -Code $script:DetectCode -ActionArgs @($script:Sync, $script:ProjectRoot, "retry")
}

function Start-SetupFromUi {
    if ([bool]$script:Sync.Running) { return }
    if (-not [bool]$script:Sync.PythonReady) {
        $script:Sync.PromptVisible = $true
        $script:Sync.PromptMode = "ask"
        $script:Sync.PromptMessage = "Python 3.11 or newer was not found. Install Python 3.13 automatically with winget now? [Y/N]"
        return
    }
    $choice = $script:ProviderBox.SelectedItem
    if ($null -eq $choice) {
        Write-InlineError "Choose a provider first."
        return
    }
    Write-InlineError ""
    $slug = [string]$choice.slug
    $key = ""
    if ([bool]$choice.requires_key) {
        $raw = ""
        if ($script:KeyVisible) { $raw = $script:KeyPlain.Text } else { $raw = $script:KeyBox.Password }
        $key = ([string]$raw).Trim()
        if ([string]::IsNullOrEmpty($key)) {
            Write-InlineError ("Enter the " + [string]$choice.api_env + " API key for " + [string]$choice.label + ".")
            if ($script:KeyVisible) { [void]$script:KeyPlain.Focus() } else { [void]$script:KeyBox.Focus() }
            return
        }
        if ($key -match '[\s\x00-\x1F]') {
            Write-InlineError "The API key contains spaces or control characters. Paste it again."
            return
        }
        if ($key.Length -gt 8192) {
            Write-InlineError "That API key is too long. Paste the key again."
            return
        }
    }
    $script:Sync.IsError = $false
    $script:Sync.Error = ""
    $script:Sync.Done = $false
    $script:Sync.Running = $true
    $script:Sync.Pct = 12
    $script:Sync.Status = "01 / 04 - Preparing Python environment"
    $script:Sync.Ticker = "checking .venv and Python dependencies"
    $script:Sync.Logs.Clear()
    $script:LogIndex = 0
    $script:DetailsBox.Clear()
    $script:ErrorAutoExpanded = $false
    $script:DoneSince = $null
    if (-not [bool]$choice.requires_key) { $key = "" }
    Start-BackgroundAction -Code $script:SetupCode -ActionArgs @($script:Sync, $script:ProjectRoot, $slug, $key)
}

function Retry-FromUi {
    if ([bool]$script:Sync.Running) { return }
    if ([bool]$script:Sync.PythonReady) {
        Start-SetupFromUi
    } else {
        Start-PythonRetry
    }
}

$script:Window = $Window
$script:ProviderBox.ItemsSource = $script:Providers
$localChoice = $script:Providers | Where-Object { $_.slug -eq "local" } | Select-Object -First 1
if ($null -ne $localChoice) { $script:ProviderBox.SelectedItem = $localChoice }

$script:HeaderDrag.Add_MouseLeftButtonDown({ try { $script:Window.DragMove() } catch {} })
$script:LogoBorder.Add_MouseLeftButtonDown({ try { $script:Window.DragMove() } catch {} })

$script:KeyBox.Add_PasswordChanged({
    if ($script:SyncingKey) { return }
    $script:SyncingKey = $true
    try { $script:KeyPlain.Text = $script:KeyBox.Password } finally { $script:SyncingKey = $false }
})
$script:KeyPlain.Add_TextChanged({
    if ($script:SyncingKey) { return }
    $script:SyncingKey = $true
    try { $script:KeyBox.Password = $script:KeyPlain.Text } finally { $script:SyncingKey = $false }
})

$script:BtnEye.Add_Click({
    if ($script:SyncingKey) { return }
    if ($script:KeyVisible) {
        $script:SyncingKey = $true
        try { $script:KeyBox.Password = $script:KeyPlain.Text } finally { $script:SyncingKey = $false }
        $script:KeyPlain.Visibility = [System.Windows.Visibility]::Collapsed
        $script:KeyBox.Visibility = [System.Windows.Visibility]::Visible
        $script:BtnEye.Content = "Show"
        $script:KeyVisible = $false
        [void]$script:KeyBox.Focus()
    } else {
        $script:SyncingKey = $true
        try { $script:KeyPlain.Text = $script:KeyBox.Password } finally { $script:SyncingKey = $false }
        $script:KeyBox.Visibility = [System.Windows.Visibility]::Collapsed
        $script:KeyPlain.Visibility = [System.Windows.Visibility]::Visible
        $script:BtnEye.Content = "Hide"
        $script:KeyVisible = $true
        [void]$script:KeyPlain.Focus()
        $script:KeyPlain.CaretIndex = $script:KeyPlain.Text.Length
    }
})

$script:ProviderBox.Add_SelectionChanged({
    if (-not $script:UiReady) { return }
    $choice = $script:ProviderBox.SelectedItem
    Write-InlineError ""
    if ($null -eq $choice) { return }
    $slug = [string]$choice.slug
    if ($script:LastProviderSlug -and $slug -ne $script:LastProviderSlug) {
        Clear-KeyFields
    }
    $script:LastProviderSlug = $slug
    if ([bool]$choice.requires_key) {
        $script:KeyHint.Text = "masked while typing - click Show to reveal"
    } else {
        Clear-KeyFields
        if ($slug -eq "skip") {
            $script:KeyHint.Text = "not needed - creates a default local .env"
        } else {
            $script:KeyHint.Text = "not needed for " + [string]$choice.label
        }
    }
})

$script:BtnDetails.Add_Click({
    if ($script:DetailsPanel.Visibility -eq [System.Windows.Visibility]::Visible) {
        Set-DetailsOpen $false
    } else {
        Set-DetailsOpen $true
    }
})

$script:BtnCopyLog.Add_Click({
    try {
        [System.Windows.Clipboard]::SetText($script:DetailsBox.Text)
        $script:BtnCopyLog.Content = "Copied"
    } catch {}
})

$script:BtnRetry.Add_Click({ Retry-FromUi })
$script:BtnPythonRetry.Add_Click({ Retry-FromUi })

$script:BtnInstall.Add_Click({ Start-SetupFromUi })

$script:BtnClose.Add_Click({
    if ([bool]$script:Sync.Running -and -not [bool]$script:Sync.Done) { return }
    $script:Window.Close()
})

$script:Window.Add_Closing({
    param($sender, $eventArgs)
    if ([bool]$script:Sync.Running -and -not [bool]$script:Sync.Done) {
        $eventArgs.Cancel = $true
    }
})

$detectBody = @'
$exe = Find-PythonExe -ProjectRoot $ProjectRoot
if ($exe) {
    $Sync.PythonPath = $exe
    $Sync.PythonReady = $true
    $Sync.NeedPython = $false
    $Sync.PromptVisible = $false
    $Sync.PromptMode = "ready"
    if (-not [bool]$Sync.Done -and -not [bool]$Sync.IsError) {
        $Sync.Status = "Ready - choose a provider and paste your API key"
        $Sync.Ticker = "existing .env, state and browser profiles are preserved"
        $Sync.Pct = 8
    }
    [void]$Sync.Logs.Add("[bootstrap] Python found: " + $exe)
} else {
    $Sync.PythonReady = $false
    $Sync.NeedPython = $true
    $Sync.PromptVisible = $true
    if ($Mode -eq "retry") {
        $Sync.PromptMode = "manual"
        $Sync.PromptMessage = "Python 3.11 or newer is still not found. Install Python 3.13, then click Check again (or close this window and run Local_4gent.bat again)."
        [void]$Sync.Logs.Add("[bootstrap] Python 3.11 or newer is still not found")
    } else {
        $Sync.PromptMode = "ask"
        $Sync.PromptMessage = "Python 3.11 or newer was not found. Install Python 3.13 automatically with winget now? [Y/N]"
        [void]$Sync.Logs.Add("[bootstrap] Python 3.11 or newer was not found")
    }
    $Sync.Status = "Python 3.11 or newer was not found"
    $Sync.Ticker = "install it automatically with winget, or install it manually"
    $Sync.Pct = 4
}
$Sync.Running = $false
'@
$script:DetectCode = "param(`$Sync, `$ProjectRoot, `$Mode)`r`n" + $FindPythonDefinition + "`r`n" + $detectBody

$wingetBody = @'
function Add-Log {
    param([string]$Line)
    [void]$Sync.Logs.Add([string]$Line)
}
$Sync.IsError = $false
$Sync.Error = ""
$Sync.Done = $false
$Sync.PromptVisible = $true
$Sync.PromptMode = "installing"
$Sync.PromptMessage = "Installing Python 3.13 with winget... live output is shown in Details."
$Sync.Status = "Installing Python 3.13 with winget"
$Sync.Ticker = "user-scope install - no project files are changed"
$Sync.Pct = 5
Add-Log "[bootstrap] starting winget install: Python.Python.3.13 (user scope)"
$exitCode = 1
try {
    $wingetCommand = Get-Command "winget" -ErrorAction SilentlyContinue | Select-Object -First 1
    $wingetPath = "winget"
    if ($null -ne $wingetCommand -and $wingetCommand.Source) { $wingetPath = [string]$wingetCommand.Source }
    $exitCode = Invoke-StreamedProcess -FilePath $wingetPath -Arguments 'install -e --id Python.Python.3.13 --scope user --accept-source-agreements --accept-package-agreements' -WorkingDirectory $ProjectRoot -OnLine {
        param($Line)
        Add-Log ("winget: " + $Line)
        $Sync.Ticker = ("winget: " + $Line)
        $Sync.Pct = [Math]::Min(22, [int]$Sync.Pct + 1)
    }
    Add-Log ("[bootstrap] winget exited with code " + $exitCode)
} catch {
    Add-Log ("[ERROR] Could not run winget: " + $_.Exception.Message)
}
try {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
} catch {}
$exe = Find-PythonExe -ProjectRoot $ProjectRoot
if ($exe) {
    $Sync.PythonPath = $exe
    $Sync.PythonReady = $true
    $Sync.NeedPython = $false
    $Sync.PromptVisible = $false
    $Sync.PromptMode = "ready"
    $Sync.IsError = $false
    $Sync.Error = ""
    $Sync.Status = "Python installed - choose a provider and paste your API key"
    $Sync.Ticker = "Python 3.13 is ready"
    $Sync.Pct = 8
    Add-Log ("[bootstrap] Python found after winget: " + $exe)
} else {
    $manual = "Python was not found after winget finished. Install Python 3.13 from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH'), then click Check again."
    if ($exitCode -ne 0) {
        $manual = "winget could not install Python (exit code $exitCode). Install Python 3.13 from https://www.python.org/downloads/windows/, then click Check again."
    }
    $Sync.PythonReady = $false
    $Sync.NeedPython = $true
    $Sync.PromptVisible = $true
    $Sync.PromptMode = "manual"
    $Sync.PromptMessage = $manual
    $Sync.IsError = $true
    $Sync.Error = $manual
    $Sync.Status = "Setup paused - Python is still needed"
    $Sync.Ticker = "install Python 3.13 manually, then click Check again"
    Add-Log ("[ERROR] " + $manual)
}
$Sync.Running = $false
'@
$script:WingetCode = "param(`$Sync, `$ProjectRoot)`r`n" + $FindPythonDefinition + "`r`n" + $BackgroundHelpers + "`r`n" + $wingetBody

$setupBody = @'
function Add-Log {
    param([string]$Line)
    [void]$Sync.Logs.Add([string]$Line)
}
function Set-Status {
    param([int]$Pct, [string]$Status, [string]$Ticker)
    $Sync.Pct = $Pct
    $Sync.Status = $Status
    $Sync.Ticker = $Ticker
}
try {
    $Sync.IsError = $false
    $Sync.Error = ""
    $Sync.Done = $false
    Set-Status 12 "01 / 04 - Preparing Python environment" "checking .venv and Python dependencies"
    Add-Log "[bootstrap] started LOCAL_4GENT first-run setup"
    $venvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    $basePython = [string]$Sync.PythonPath
    if (-not (Test-Path -LiteralPath $venvPython)) {
        Set-Status 15 "01 / 04 - Creating private Python environment" "running python -m venv .venv"
        Add-Log "[bootstrap] creating .venv"
        $code = Invoke-StreamedProcess -FilePath $basePython -Arguments '-m venv ".venv"' -WorkingDirectory $ProjectRoot -OnLine {
            param($Line)
            Add-Log ("venv: " + $Line)
        }
        if ($code -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
            $dir = Join-Path $ProjectRoot ".venv"
            throw ("Could not create the Python environment in " + $dir + " (python -m venv exit code " + $code + "). Check the Details log for the exact error; make sure the folder is writable, then try again.")
        }
        Add-Log "[bootstrap] .venv created"
    }

    $worker = Join-Path $ProjectRoot "setup_wizard.py"
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $venvPython
    $psi.Arguments = '"' + $worker + '" --splash-worker'
    $psi.WorkingDirectory = $ProjectRoot
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    try { $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
    try { $psi.StandardInputEncoding = New-Object System.Text.UTF8Encoding($false) } catch {}
    $proc = [System.Diagnostics.Process]::Start($psi)
    $payload = @{ provider = $Provider; api_key = $ApiKey } | ConvertTo-Json -Compress
    $proc.StandardInput.WriteLine($payload)
    $proc.StandardInput.Close()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    while (-not $proc.StandardOutput.EndOfStream) {
        $line = $proc.StandardOutput.ReadLine()
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        try {
            $evt = $line | ConvertFrom-Json
        } catch {
            Add-Log $line
            continue
        }
        switch ([string]$evt.type) {
            "status" {
                $Sync.Pct = [int]$evt.pct
                $Sync.Status = [string]$evt.status
                $Sync.Ticker = [string]$evt.ticker
            }
            "log" {
                Add-Log ([string]$evt.line)
            }
            "error" {
                $Sync.IsError = $true
                $Sync.Error = [string]$evt.message
                $Sync.Status = "Setup paused - check the error details"
                $Sync.Ticker = [string]$evt.message
                Add-Log ("[ERROR] " + [string]$evt.message)
            }
            "done" {
                $Sync.Pct = 100
                $Sync.Status = "Setup complete - starting Local_4gent"
                $Sync.Ticker = "ready"
                $Sync.Done = $true
            }
        }
    }
    $proc.WaitForExit()
    try {
        $stderrText = $stderrTask.Result
        if ($stderrText -and $stderrText.Trim().Length -gt 0) {
            foreach ($stderrLine in ($stderrText -split "`r?`n")) {
                if ($stderrLine.Trim().Length -gt 0) { Add-Log ("stderr: " + $stderrLine) }
            }
        }
    } catch {}
    if (-not [bool]$Sync.Done -and -not [bool]$Sync.IsError) {
        $message = "Setup worker exited with code " + $proc.ExitCode + "."
        $Sync.IsError = $true
        $Sync.Error = $message
        $Sync.Status = "Setup paused - check the error details"
        $Sync.Ticker = $message
        Add-Log ("[ERROR] " + $message)
    }
} catch {
    $message = [string]$_.Exception.Message
    $Sync.IsError = $true
    $Sync.Error = $message
    $Sync.Status = "Setup paused - check the error details"
    $Sync.Ticker = $message
    Add-Log ("[ERROR] " + $message)
} finally {
    $Sync.Running = $false
}
'@
$script:SetupCode = "param(`$Sync, `$ProjectRoot, `$Provider, `$ApiKey)`r`n" + $BackgroundHelpers + "`r`n" + $setupBody

function Update-SplashState {
    Complete-BackgroundAction
    $sync = $script:Sync

    $count = $sync.Logs.Count
    if ($script:LogIndex -gt $count) { $script:LogIndex = 0 }
    $logChanged = $false
    while ($script:LogIndex -lt $count) {
        $line = [string]$sync.Logs[$script:LogIndex]
        $script:DetailsBox.AppendText($line + "`r`n")
        $script:LogIndex++
        $logChanged = $true
    }
    if ($logChanged) { $script:DetailsBox.ScrollToEnd() }

    $status = [string]$sync.Status
    if ($status -ne $script:LastStatus) {
        $script:StatusText.Text = $status
        $script:LastStatus = $status
    }
    $ticker = [string]$sync.Ticker
    if ($ticker -ne $script:LastTicker) {
        $script:TickerText.Text = $ticker
        $script:LastTicker = $ticker
    }

    $pct = [Math]::Max(0, [Math]::Min(100, [int]$sync.Pct))
    $width = 0
    if ($pct -gt 0) {
        $width = [Math]::Max(4, [Math]::Round([double]$script:ProgressTrack.ActualWidth * ($pct / 100.0)))
    }
    $script:ProgressFill.Width = $width
    if ([bool]$sync.IsError) {
        $script:ProgressFill.Background = $script:BrushError
        $script:AccentBar.Background = $script:BrushError
        $script:StatusText.Foreground = $script:BrushErrorHero
    } else {
        $script:ProgressFill.Background = $script:BrushAccent
        $script:AccentBar.Background = $script:BrushAccent
        $script:StatusText.Foreground = $script:BrushText
    }

    if ([bool]$sync.PromptVisible) {
        $mode = [string]$sync.PromptMode
        $message = [string]$sync.PromptMessage
        if ($mode -ne $script:LastPromptMode -or $message -ne $script:LastPromptMessage) {
            Show-ProviderPrompt -Mode $mode -Message $message
            $script:LastPromptMode = $mode
            $script:LastPromptMessage = $message
        }
    } elseif ($script:PromptPanel.Visibility -ne [System.Windows.Visibility]::Collapsed) {
        $script:PromptPanel.Visibility = [System.Windows.Visibility]::Collapsed
        $script:LastPromptMode = ""
        $script:LastPromptMessage = ""
    }

    if ([bool]$sync.IsError) {
        $script:ErrorActions.Visibility = [System.Windows.Visibility]::Visible
        if (-not $script:ErrorAutoExpanded) {
            $script:ErrorAutoExpanded = $true
            Set-DetailsOpen $true
        }
    } else {
        $script:ErrorActions.Visibility = [System.Windows.Visibility]::Collapsed
        if (-not [bool]$sync.Running -and -not [bool]$sync.Done) {
            $script:ErrorAutoExpanded = $false
        }
    }

    $choice = $script:ProviderBox.SelectedItem
    $needsKey = ($null -ne $choice) -and [bool]$choice.requires_key
    $canEdit = (-not [bool]$sync.Running) -and [bool]$sync.PythonReady -and (-not [bool]$sync.Done)
    $script:ProviderBox.IsEnabled = $canEdit
    $script:BtnInstall.IsEnabled = $canEdit
    $script:BtnEye.IsEnabled = ($canEdit -and $needsKey)
    $script:KeyBox.IsEnabled = ($canEdit -and $needsKey)
    $script:KeyPlain.IsEnabled = ($canEdit -and $needsKey)
    $script:BtnClose.IsEnabled = (-not ([bool]$sync.Running -and -not [bool]$sync.Done))

    if ([bool]$sync.Done -and -not [bool]$sync.Running) {
        if ($null -eq $script:DoneSince) { $script:DoneSince = [DateTime]::UtcNow }
        if ((([DateTime]::UtcNow) - $script:DoneSince).TotalMilliseconds -ge 500) {
            $script:Window.Close()
        }
    }
}

$script:BtnPythonYes.Add_Click({
    if ([bool]$script:Sync.Running) { return }
    $script:Sync.IsError = $false
    $script:Sync.Error = ""
    $script:Sync.Done = $false
    $script:Sync.Running = $true
    $script:Sync.PromptVisible = $true
    $script:Sync.PromptMode = "installing"
    $script:Sync.PromptMessage = "Installing Python 3.13 with winget... live output is shown in Details."
    $script:Sync.Status = "Installing Python 3.13 with winget"
    $script:Sync.Ticker = "user-scope install - no project files are changed"
    $script:Sync.Pct = 5
    [void]$script:Sync.Logs.Add("[bootstrap] automatic Python install approved with winget")
    Set-DetailsOpen $true
    Start-BackgroundAction -Code $script:WingetCode -ActionArgs @($script:Sync, $script:ProjectRoot)
})

$script:Window.Add_PreviewKeyDown({
    param($sender, $eventArgs)
    if (-not [bool]$script:Sync.PromptVisible) { return }
    if ([string]$script:Sync.PromptMode -ne "ask") { return }
    if ([bool]$script:Sync.Running) { return }
    $key = $eventArgs.Key
    if ($key -eq [System.Windows.Input.Key]::Y) {
        $eventArgs.Handled = $true
        $script:BtnPythonYes.RaiseEvent((New-Object System.Windows.RoutedEventArgs([System.Windows.Controls.Button]::ClickEvent)))
    } elseif ($key -eq [System.Windows.Input.Key]::N) {
        $eventArgs.Handled = $true
        $script:BtnPythonNo.RaiseEvent((New-Object System.Windows.RoutedEventArgs([System.Windows.Controls.Button]::ClickEvent)))
    }
})

$script:BtnPythonNo.Add_Click({
    if ([bool]$script:Sync.Running) { return }
    $manual = "Install Python 3.13 from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH'). Then click Check again, or close this window and run Local_4gent.bat again."
    $script:Sync.PythonReady = $false
    $script:Sync.NeedPython = $true
    $script:Sync.PromptVisible = $true
    $script:Sync.PromptMode = "manual"
    $script:Sync.PromptMessage = $manual
    $script:Sync.Status = "Python 3.11 or newer is required"
    $script:Sync.Ticker = "install Python 3.13 manually, then click Check again"
    $script:Sync.Pct = 4
    [void]$script:Sync.Logs.Add("[bootstrap] automatic Python install declined; manual instructions shown")
    Set-DetailsOpen $true
})

$script:UiReady = $true
if ($null -ne $localChoice) {
    $script:LastProviderSlug = [string]$localChoice.slug
    if ([bool]$localChoice.requires_key) {
        $script:KeyHint.Text = "masked while typing - click Show to reveal"
    } else {
        $script:KeyHint.Text = "not needed for " + [string]$localChoice.label
    }
}
Show-LogoFrame 0

if ($ValidateOnly) {
    Write-Output ("splash-ok providers={0} frames={1}" -f $script:Providers.Count, $script:LogoFrames.Count)
    exit 0
}

$script:Timer = New-Object System.Windows.Threading.DispatcherTimer
$script:Timer.Interval = [TimeSpan]::FromMilliseconds([Math]::Max(60, [int]$logoData.tick_ms))
$script:Timer.Add_Tick({
    $script:AnimTick = ($script:AnimTick + 1) % $script:LogoFrames.Count
    Show-LogoFrame $script:AnimTick
    Update-SplashState
})

Start-BackgroundAction -Code $script:DetectCode -ActionArgs @($script:Sync, $script:ProjectRoot, "initial")
$script:Timer.Start()
[void]$script:Window.ShowDialog()
$script:Timer.Stop()
Complete-BackgroundAction

if ([bool]$script:Sync.Done) { exit 0 }
if ([bool]$script:Sync.IsError) { exit 1 }
exit 2







