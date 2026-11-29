from django import forms
from .models import UserClickLog


class ActivityLogFilterForm(forms.Form):
    search = forms.CharField(required=False, label="세부정보 검색", widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "설문명 또는 클릭 내용"}))
    log_type = forms.ChoiceField(required=False, label="로그 종류", choices=[("", "전체 종류"), *UserClickLog.LOG_TYPE_CHOICES], widget=forms.Select(attrs={"class": "form-select"}))
    start_date = forms.DateField(required=False, label="시작일", widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}))
    end_date = forms.DateField(required=False, label="종료일", widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}))

    def clean(self):
        data = super().clean()
        if data.get("start_date") and data.get("end_date") and data["start_date"] > data["end_date"]:
            raise forms.ValidationError("시작일은 종료일보다 늦을 수 없습니다.")
        return data
from django.contrib.auth.forms import SetPasswordForm as DjangoSetPasswordForm, AuthenticationForm, UsernameField
from django.contrib.auth.forms import UserCreationForm


class MyLoginForm(AuthenticationForm):
    username = UsernameField(widget=forms.TextInput(attrs={"autofocus": True, "placeholder": "아이디"}), label="아이디")

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not user.is_superuser:
            raise self.get_invalid_login_error()


class MyAuthenticationForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        fields = ("username",)
        labels = {
            "username": "아이디"
        }

    def __init__(self, *args, **kwargs):
        super(MyAuthenticationForm, self).__init__(*args, **kwargs)

        # Customizing placeholders for fields
        self.fields['username'].widget.attrs.update({
            'placeholder': '아이디를 입력하세요',
            'class': 'form-control'
        })


class EmailPasswordResetRequestForm(forms.Form):
    """이메일로 비밀번호 찾기 시 입력 field
        """

    username = forms.CharField(max_length=100, label="아이디")
    email = forms.EmailField(label="이메일(Zepp life 계정을 입력해주세요)",
                             widget=forms.EmailInput(attrs={'placeholder': '이메일'}))

class PhoneNumberPasswordResetRequestForm(forms.Form):
    """핸드폰 번호로 비밀번호 찾기 시 입력 field
        """

    username = forms.CharField(max_length=100, label="아이디")
    phone_number = forms.CharField(
        max_length=15,
        label="전화번호 입력",
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "전화번호 입력. 숫자만 입력해 주세요",
            'pattern': '[0-9-]+',  # 숫자와 하이픈 허용하는 패턴 (대시 없음)
            'maxlength': '11',  # 예시: 최대 11자리 숫자로 제한
            'required': True
        }))


class VerifyCodeForm(forms.Form):
    """인증코드 field
        """
    verification_code = forms.CharField(max_length=8, label="인증번호")


class SetPasswordForm(DjangoSetPasswordForm):
    """새로운 비밀번호 입력
        """
    new_password1 = forms.CharField(
        label="새 비밀번호",
        strip=False,
        widget=forms.PasswordInput,
    )
    new_password2 = forms.CharField(
        label="새 비밀번호 확인",
        strip=False,
        widget=forms.PasswordInput,
    )


class FindUsernameForm(forms.Form):
    """아이디 찾기 시 입력 field
        """
    name = forms.CharField(max_length=100, label="이름",
                           widget=forms.TextInput(attrs={'placeholder': '홍길동'}))

    email = forms.EmailField(label="이메일(Zepp life 계정을 입력해주세요)",
                             widget=forms.EmailInput(attrs={'placeholder': '이메일'}))


class PhoneNumberChangeForm(forms.Form):
    phone_number = forms.CharField(
        max_length=15,
        label="새로운 전화번호",
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "전화번호 입력. 숫자만 입력해 주세요",
            'pattern': '[0-9-]+',  # 숫자와 하이픈 허용하는 패턴 (대시 없음)
            'maxlength': '11',  # 예시: 최대 11자리 숫자로 제한
            'required': True
        })
    )
