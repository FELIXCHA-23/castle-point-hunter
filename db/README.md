# DB 변경 자동 적용
`db/migrations/` 에 `.sql` 파일을 넣어 main 에 올리면 GitHub Actions(`db-apply`)가 헌터스 DB 에 실행합니다.
- 파일 이름 순서대로, **파일마다 한 번만** 실행됩니다(`castle.migrations` 에 기록). 고칠 때는 새 파일을 만듭니다.
- `create or replace` 처럼 다시 실행해도 안전하게 씁니다. 같은 내용을 `supabase_setup.sql` 에도 반영해 둡니다.
- 공개 저장소이므로 학생 정보·비밀번호·키는 넣지 않습니다.
